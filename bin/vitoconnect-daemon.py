#!/usr/bin/env python3
"""
Vitoconnect Daemon for LoxBerry
Powered by PyViCare & paho-mqtt.
Provides bidirectional MQTT communication, automatic feature discovery,
change detection, and API quota tracking for Viessmann heating systems.
"""

import os
import sys
import time
import json
import math
import re
import stat
import tempfile
import signal
import logging
import threading
from pathlib import Path
from datetime import datetime, timedelta

# Import MQTT client
try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None

# Import PyViCare
try:
    from PyViCare.PyViCare import PyViCare
    from PyViCare.PyViCareUtils import (
        PyViCareNotSupportedFeatureError,
        PyViCareRateLimitError,
        PyViCareInvalidDataError,
    )
except ImportError:
    PyViCare = None

    class PyViCareNotSupportedFeatureError(Exception):
        pass

    class PyViCareRateLimitError(Exception):
        pass

    class PyViCareInvalidDataError(Exception):
        pass

# Configure logging
logger = logging.getLogger("vitoconnect-daemon")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# LoxBerry environment
LBHOMEDIR = os.environ.get("LBHOMEDIR", "/opt/loxberry")
PLUGIN_NAME = "Vitoconnect"

def map_loglevel(level_val) -> int:
    """Map LoxBerry numeric loglevel (0-7) or string name to Python logging level."""
    if level_val is None:
        return logging.INFO

    # If string like "DEBUG", "INFO", "WARNING", "ERROR"
    if isinstance(level_val, str):
        val_str = level_val.strip().upper()
        if val_str in ("7", "DEBUG", "DEB"):
            return logging.DEBUG
        if val_str in ("6", "INFO", "INF"):
            return logging.INFO
        if val_str in ("5", "NOTICE", "NOTE"):
            return logging.INFO
        if val_str in ("4", "WARNING", "WARN"):
            return logging.WARNING
        if val_str in ("3", "ERROR", "ERR"):
            return logging.ERROR
        if val_str in ("2", "CRITICAL", "CRIT"):
            return logging.CRITICAL
        try:
            level_int = int(val_str)
            return map_loglevel(level_int)
        except ValueError:
            pass

    if isinstance(level_val, (int, float)):
        lvl = int(level_val)
        if lvl >= 7:
            return logging.DEBUG
        if lvl >= 5:  # 5=Notice, 6=Info
            return logging.INFO
        if lvl == 4:  # 4=Warning
            return logging.WARNING
        if lvl <= 3:  # 3=Error, 2=Crit, 1=Alert, 0=Emerg
            return logging.ERROR

    return logging.INFO

def get_configured_loglevel(config_data: dict = None) -> int:
    """Detect loglevel from LoxBerry environment, plugindatabase.json, or plugin config."""
    # 1. Environment variable (e.g. LBPLOGLEVEL passed by LoxBerry daemon runner)
    env_lvl = os.environ.get("LBPLOGLEVEL") or os.environ.get("LOGLEVEL")
    if env_lvl is not None and str(env_lvl).strip():
        return map_loglevel(env_lvl)

    # 2. Check plugin config.json
    if config_data:
        cfg_lvl = (
            config_data.get("loglevel")
            or config_data.get("LogLevel")
            or config_data.get("log_level")
            or config_data.get("logging", {}).get("level")
        )
        if cfg_lvl is not None:
            return map_loglevel(cfg_lvl)

    # 3. Read LoxBerry system plugindatabase.json
    plugindb_paths = [
        Path(LBHOMEDIR) / "data" / "system" / "plugindatabase.json",
        Path("/opt/loxberry/data/system/plugindatabase.json"),
    ]
    for p in plugindb_paths:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    pdb = json.load(f)
                plugins = pdb.get("plugins", {})
                for _, pinfo in plugins.items():
                    if (
                        pinfo.get("name") == PLUGIN_NAME
                        or pinfo.get("folder") == PLUGIN_NAME
                        or pinfo.get("name") == PLUGIN_NAME.lower()
                        or pinfo.get("folder") == PLUGIN_NAME.lower()
                    ):
                        lvl = pinfo.get("loglevel")
                        if lvl is not None:
                            return map_loglevel(lvl)
            except Exception:
                pass

    return logging.INFO

def apply_loglevel(level: int):
    """Set log level for root logger, daemon logger and dependencies."""
    logger.setLevel(level)
    for handler in logging.root.handlers:
        handler.setLevel(level)
    logging.root.setLevel(level)
    if level == logging.DEBUG:
        logging.getLogger("paho").setLevel(logging.INFO)  # keep MQTT socket ping quiet unless needed


def resolve_plugin_path(env_var, subdir):
    val = os.environ.get(env_var)
    if val:
        p = Path(val)
        if p.name == PLUGIN_NAME:
            return p
        return p / PLUGIN_NAME
    return Path(LBHOMEDIR) / subdir / "plugins" / PLUGIN_NAME

LBPCONFIG = resolve_plugin_path("LBPCONFIG", "config")
LBPDATA = resolve_plugin_path("LBPDATA", "data")
LBPLOG = resolve_plugin_path("LBPLOG", "log")

def get_config_file():
    candidates = [
        LBPCONFIG / "config.json",
        Path(LBHOMEDIR) / "config" / "plugins" / PLUGIN_NAME / "config.json",
        Path("/opt/loxberry/config/plugins/Vitoconnect/config.json"),
        Path(__file__).resolve().parent.parent / "config" / "config.json",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]

CONFIG_FILE = get_config_file()
TOKEN_FILE = LBPDATA / "token.save"
QUOTA_FILE = LBPDATA / "quota.json"
PID_FILE = Path("/run/shm") / f"{PLUGIN_NAME}.pid"
STATS_FILE = Path("/run/shm") / f"{PLUGIN_NAME}_stats.json"

if not Path("/run/shm").exists():
    PID_FILE = Path("/tmp") / f"{PLUGIN_NAME}.pid"
    STATS_FILE = Path("/tmp") / f"{PLUGIN_NAME}_stats.json"


class QuotaTracker:
    """Tracks Viessmann API calls within a rolling 24-hour window with persistent storage."""

    def __init__(self, limit=1450, storage_path: Path = None, save_interval: int = 300, save_every_n: int = 5):
        self.limit = limit
        self.storage_path = storage_path
        self.save_interval = save_interval
        self.save_every_n = save_every_n
        self._last_save = time.time()
        self._unsaved_calls = 0
        self.call_timestamps = []
        self.load()

    def load(self):
        """Load persisted API call timestamps and prune entries older than 24 hours."""
        if not self.storage_path or not self.storage_path.exists():
            return
        try:
            with open(self.storage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                raw_ts = data.get("timestamps", [])
            elif isinstance(data, list):
                raw_ts = data
            else:
                raw_ts = []
            self.call_timestamps = [
                float(t) for t in raw_ts if isinstance(t, (int, float))
            ]
            self.prune()
            if self.call_timestamps:
                logger.info(f"Loaded {len(self.call_timestamps)} persisted API quota timestamps from {self.storage_path}")
        except Exception as e:
            logger.warning(f"Could not load quota history from {self.storage_path}: {e}")
            self.call_timestamps = []

    def save(self, force: bool = False):
        """Atomically persist call timestamps to disk (throttled unless force=True)."""
        if not self.storage_path:
            return
        self.prune()
        now = time.time()
        if not force and self._unsaved_calls < self.save_every_n and (now - self._last_save) < self.save_interval:
            return
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.storage_path.with_suffix(".tmp")
            payload = {
                "timestamps": self.call_timestamps,
                "updated": datetime.now().isoformat(),
            }
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(str(tmp_path), str(self.storage_path))
            self._unsaved_calls = 0
            self._last_save = now
        except Exception as e:
            logger.warning(f"Could not save quota history to {self.storage_path}: {e}")

    def record_call(self):
        now = time.time()
        self.call_timestamps.append(now)
        self.prune()
        self._unsaved_calls += 1
        self.save(force=False)

    def prune(self):
        cutoff = time.time() - 86400  # 24 hours
        self.call_timestamps = [t for t in self.call_timestamps if t > cutoff]

    def count_24h(self):
        self.prune()
        return len(self.call_timestamps)

    def remaining_24h(self):
        return max(0, self.limit - self.count_24h())

    def is_quota_critical(self):
        return self.remaining_24h() < 100


class VitoconnectDaemon:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.config = {}
        self.vicare = None
        self.devices = []
        self.mqtt_client = None
        self.running = False
        self.quota = QuotaTracker(storage_path=QUOTA_FILE)
        self.last_published = {}
        self.last_heartbeat = 0
        self.force_poll = False
        self.base_topic = "vitoconnect"
        self.poll_interval = 120
        self.heartbeat_interval = 1800  # 30 min: republish unchanged Viessmann values
        # Dedicated daemon heartbeat: independent of Viessmann API calls/polling.
        self.daemon_heartbeat_interval = 60  # seconds
        self._daemon_heartbeat_stop = threading.Event()
        self._daemon_heartbeat_thread = None
        # MQTT-triggered self-restart is handled by the main thread (not the
        # paho-mqtt callback thread) so the network loop can shut down cleanly.
        self._mqtt_restart_requested = threading.Event()
        self._mqtt_restart_cooldown = 120  # seconds, persists across os.execv()
        try:
            self._last_mqtt_restart_at = float(
                os.environ.get("VITOCONNECT_LAST_MQTT_RESTART_AT", "0")
            )
        except (ValueError, TypeError):
            self._last_mqtt_restart_at = 0.0
        self.current_loglevel = None
        self.rate_limit_until = 0
        self.consecutive_invalid_data = 0
        # Updated after a self-initiated config write to avoid unnecessary
        # Viessmann re-authentication in the config-file watchdog.
        self._last_cfg_mtime_ns = None
        # Updated during normal feature polling; does not create extra API requests.
        self._schedule_constraints = {}
        self._last_schedule_write = {}
        # Avoid repeating the same API-vs-telemetry diagnostic on every poll.
        self._device_online_diagnostics = {}

    def apply_poll_interval(self):
        """Apply the same interval representation used by the existing web UI."""
        interval_raw = self.config.get("Cron", {}).get("interval", "120")
        # When the UI stores a minute count such as '3' rather than '180' or
        # '3min', resolve it against its real selectable option values first.
        options = self._poll_interval_web_choices(interval_raw)
        matching = [seconds for seconds, raw in options.items()
                    if str(raw) == str(interval_raw).strip()]
        if matching:
            self.poll_interval = matching[0]
            return
        # Preserve the plugin's legacy formats, including 'hourly'.
        try:
            if isinstance(interval_raw, str):
                s = interval_raw.strip().lower()
                if s == "hourly":
                    self.poll_interval = 900
                elif "min" in s:
                    mins = int(s.replace("min", ""))
                    self.poll_interval = max(60, mins * 60)
                else:
                    self.poll_interval = max(60, int(s))
            else:
                self.poll_interval = max(60, int(interval_raw))
        except Exception:
            self.poll_interval = 120

    def effective_poll_interval(self) -> int:
        """Return the interval currently used, including the low-quota throttle."""
        if self.quota.is_quota_critical():
            return max(300, self.poll_interval * 2)
        return self.poll_interval

    def publish_poll_interval_status(self, force: bool = False):
        """Expose the configured poll interval via the quota and legacy config topics.

        The effective interval remains an internal quota-protection mechanism;
        it is not exposed as a second data point.
        """
        for branch in ("quota", "config"):
            self.publish(f"{self.base_topic}/{branch}/poll_interval", self.poll_interval,
                         retain=True, force=force)

    def publish_poll_interval_result(self, result: dict):
        """Publish the same set-command acknowledgement on both topic branches."""
        payload = json.dumps(result)
        for branch in ("quota", "config"):
            self.publish(f"{self.base_topic}/{branch}/poll_interval_result", payload, force=True)

    @staticmethod
    def _interval_seconds_from_ui_option(raw_value: str, display_label: str):
        """Convert a rendered poll-interval select option into seconds."""
        value = raw_value.strip().lower()
        # Never copy PHP/JS expressions from a template into config.json.
        if not re.fullmatch(r"(?:[0-9]+(?:s|sec|secs|min|mins|h|hr|hour|hours)?|hourly)", value):
            return None
        label = re.sub(r"<[^>]*>", " ", display_label).strip().lower()
        label_match = re.search(
            r"(\d+)\s*(sekunden?|seconds?|sec|s|minuten?|minutes?|mins?|stunden?|hours?|hrs?)\b",
            label,
        )
        if label_match:
            number = int(label_match.group(1))
            unit = label_match.group(2)
            if unit.startswith(("sek", "sec")) or unit == "s":
                return number
            if unit.startswith(("min",)):
                return number * 60
            if unit.startswith(("stu", "hou", "hr")):
                return number * 3600
        if value.isdecimal():
            return int(value)
        match = re.fullmatch(r"(\d+)\s*(s|sec|secs|min|mins|h|hr|hour|hours)", value)
        if match:
            number, unit = int(match.group(1)), match.group(2)
            return number * (3600 if unit in ("h", "hr", "hour", "hours")
                             else 60 if unit.startswith("min") else 1)
        return None

    def _poll_interval_web_choices(self, current_raw=None):
        """Discover dropdown choices from the installed web UI; return seconds->stored value.

        The frontend is authoritative when a literal interval <select> is found.
        Otherwise use a deliberately conservative fallback of common minute
        intervals and preserve the current Cron.interval representation style.
        """
        cached = getattr(self, "_cached_poll_choices", None)
        if cached is not None:
            return dict(cached)

        frontend_dir = Path(LBHOMEDIR) / "webfrontend/htmlauth/plugins" / PLUGIN_NAME
        choices = {}
        if frontend_dir.is_dir():
            candidates = []
            for ext in ("*.php", "*.html", "*.htm", "*.tpl"):
                candidates.extend(frontend_dir.rglob(ext))
            # Never scan unrelated huge/vendor files. LoxBerry plugin UI is small.
            for path in candidates[:100]:
                try:
                    if path.stat().st_size > 1_000_000:
                        continue
                    source = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for select_match in re.finditer(r"<select\b([^>]*)>(.*?)</select>", source,
                                                flags=re.I | re.S):
                    attrs, body = select_match.groups()
                    if not re.search(r"interval|cron", attrs, flags=re.I):
                        continue
                    select_choices = {}
                    for opt in re.finditer(r"<option\b([^>]*)>(.*?)</option>", body,
                                           flags=re.I | re.S):
                        value_match = re.search(
                            r"\bvalue\s*=\s*([\"'])(.*?)\1", opt.group(1), re.I | re.S)
                        if not value_match:
                            continue
                        raw = value_match.group(2).strip()
                        seconds = self._interval_seconds_from_ui_option(raw, opt.group(2))
                        if seconds is not None and 60 <= seconds <= 86400:
                            select_choices[seconds] = raw
                    # Reject unrelated selects and incomplete template fragments.
                    if len(select_choices) >= 2:
                        choices.update(select_choices)
            if len(choices) >= 2:
                logger.debug("Polling options read from web UI: %s", sorted(choices))
                self._cached_poll_choices = dict(choices)
                return choices

        # When the UI has dynamic PHP-generated options, avoid accepting every
        # arbitrary integer. The conservative fallback can be refined once the
        # exact dropdown source is available.
        known_seconds = (60, 120, 180, 300, 600, 900)
        current = str(current_raw if current_raw is not None else
                      self.config.get("Cron", {}).get("interval", "120")).strip().lower()
        use_min_suffix = bool(re.fullmatch(r"\d+min", current))
        choices = {n: (f"{n // 60}min" if use_min_suffix else str(n))
                   for n in known_seconds}
        logger.debug("Dropdown could not be parsed; using conservative poll intervals: %s",
                     known_seconds)
        return choices

    def set_poll_interval(self, value: str) -> bool:
        """Persist a new polling interval in Cron.interval (integer seconds).

        A rejected write leaves the existing configuration and interval intact.
        """
        raw = str(value).strip()
        number_match = re.fullmatch(r"([0-9]+)(?:\.0+)?", raw)
        if not number_match or len(number_match.group(1)) > 8:
            reason = "expected whole seconds (e.g. 300 or 300.0)"
            logger.warning("Rejected poll interval %r: %s", value, reason)
            self.publish_poll_interval_result({"ok": False, "error": reason})
            return False
        seconds = int(number_match.group(1))
        tmp_path = None
        try:
            # Always start from the current file, not just the cached in-memory
            # settings, so unrelated plugin settings are not overwritten.
            with self.config_path.open("r", encoding="utf-8") as handle:
                cfg = json.load(handle)
            if not isinstance(cfg, dict):
                raise ValueError("config.json does not contain a JSON object")
            cron = cfg.get("Cron", {})
            if not isinstance(cron, dict):
                raise ValueError("Cron config section is not a JSON object")
            choices = self._poll_interval_web_choices(cron.get("interval", "120"))
            if seconds not in choices:
                reason = ("not a selectable web UI interval; allowed seconds: " +
                          ", ".join(str(n) for n in sorted(choices)))
                logger.warning("Rejected poll interval %s: %s", seconds, reason)
                self.publish_poll_interval_result({
                    "ok": False, "error": reason, "allowed_seconds": sorted(choices)})
                return False
            # Use the exact option value from the frontend where available.
            # In particular, preserve e.g. '3min' instead of storing '180'
            # when the existing web UI uses minute-suffixed option values.
            selected_value = choices[seconds]
            cron["interval"] = selected_value
            cfg["Cron"] = cron

            original_stat = self.config_path.stat()
            fd, tmp_path = tempfile.mkstemp(
                prefix=".config-poll-", suffix=".tmp",
                dir=str(self.config_path.parent),
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(cfg, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, stat.S_IMODE(original_stat.st_mode))
            # Keep config ownership intact where possible (e.g. when run as root).
            if hasattr(os, "chown"):
                try:
                    new_stat = os.stat(tmp_path)
                    if (new_stat.st_uid, new_stat.st_gid) != (original_stat.st_uid, original_stat.st_gid):
                        os.chown(tmp_path, original_stat.st_uid, original_stat.st_gid)
                except OSError:
                    pass
            os.replace(tmp_path, self.config_path)
            tmp_path = None

            self.config = cfg
            self.apply_poll_interval()
            # The daemon itself updated only Cron.interval. Do not trigger
            # config-reload OAuth reinitialization in the main loop.
            self._last_cfg_mtime_ns = self.config_path.stat().st_mtime_ns
            logger.info("Polling interval set to %d seconds via MQTT and saved in %s",
                        self.poll_interval, self.config_path)
            self.publish_poll_interval_status(force=True)
            self.publish_poll_interval_result({"ok": True, "seconds": self.poll_interval})
            return True
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logger.error("Failed to save polling interval: %s", exc)
            self.publish_poll_interval_result({"ok": False, "error": "config save failed"})
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def load_config(self):
        if not self.config_path.exists():
            logger.error(f"Config file not found: {self.config_path}")
            return False
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                self.config = json.load(f)
            self.apply_poll_interval()
            self.update_loglevel()
            logger.info(f"Configuration loaded successfully (polling interval: {self.poll_interval}s)")
            return True
        except Exception as e:
            logger.error(f"Error reading config: {e}")
            return False

    def update_loglevel(self):
        """Read and apply configured log level from LoxBerry / config."""
        lvl = get_configured_loglevel(self.config)
        if lvl != self.current_loglevel:
            old_name = logging.getLevelName(self.current_loglevel) if self.current_loglevel else "INIT"
            self.current_loglevel = lvl
            apply_loglevel(lvl)
            lvl_name = logging.getLevelName(lvl)
            if old_name != "INIT":
                logger.info(f"LoxBerry log level changed from {old_name} to {lvl_name} ({lvl})")
            else:
                logger.info(f"LoxBerry log level initialized to {lvl_name} ({lvl})")



    def get_mqtt_settings(self):
        """Determine MQTT broker settings (LoxBerry MQTT Gateway or custom)."""
        mqtt_cfg = self.config.get("MQTT", {})
        enabled = mqtt_cfg.get("enabled", True)
        if isinstance(enabled, str):
            enabled = enabled.lower() in ["1", "true", "on", "yes"]

        if not enabled:
            return None

        self.base_topic = mqtt_cfg.get("topic", "vitoconnect").strip("/")

        host = (mqtt_cfg.get("host") or "").strip()
        user = (mqtt_cfg.get("user") or "").strip()
        password = mqtt_cfg.get("pass") or ""
        port = 1883

        # 1. Try official LoxBerry Python SDK if available (LoxBerry 4+)
        if not host or not user:
            try:
                # Add LoxBerry libs to sys.path if not present
                lb_pylib = Path(LBHOMEDIR) / "libs" / "pythonlib"
                if lb_pylib.exists() and str(lb_pylib) not in sys.path:
                    sys.path.insert(0, str(lb_pylib))
                from loxberry import io as lb_io
                cred = lb_io.mqtt_connectiondetails()
                if cred:
                    if not host and cred.get("brokerhost"):
                        host = str(cred.get("brokerhost")).strip()
                    if cred.get("brokerport"):
                        try:
                            port = int(cred.get("brokerport"))
                        except ValueError:
                            pass
                    if not user and cred.get("brokeruser"):
                        user = str(cred.get("brokeruser")).strip()
                    if not password and cred.get("brokerpass"):
                        password = str(cred.get("brokerpass"))
                    logger.info(f"Loaded MQTT settings via LoxBerry SDK (loxberry.io) for user '{user}'")
            except Exception as e:
                logger.debug(f"loxberry.io SDK not available or failed: {e}")

        # 2. Auto-detect LoxBerry MQTT settings from configuration files if host or credentials are empty
        if not host or not user:
            candidates = [
                # LoxBerry 3 / 4 Core: /opt/loxberry/config/system/general.json
                Path(LBHOMEDIR) / "config" / "system" / "general.json",
                Path("/opt/loxberry/config/system/general.json"),
                # LoxBerry system MQTT Gateway config
                Path(LBHOMEDIR) / "config" / "system" / "mqttgateway.json",
                Path("/opt/loxberry/config/system/mqttgateway.json"),
                # Shared memory cache
                Path("/dev/shm/mqttgateway.json"),
                Path("/run/shm/mqttgateway.json"),
                # Legacy plugin location
                Path(LBHOMEDIR) / "config" / "plugins" / "mqttgateway" / "mqtt.json",
            ]
            for cand in candidates:
                if cand.exists():
                    try:
                        with open(cand, "r", encoding="utf-8") as f:
                            data = json.load(f)

                        # 1. Check LoxBerry system general.json structure: { "Mqtt": { "Brokerhost", "Brokeruser", ... } }
                        mqtt_sec = data.get("Mqtt") or data.get("mqtt")
                        if isinstance(mqtt_sec, dict):
                            det_host = mqtt_sec.get("Brokerhost") or mqtt_sec.get("brokerhost") or mqtt_sec.get("Brokeraddress")
                            det_port = mqtt_sec.get("Brokerport") or mqtt_sec.get("brokerport")
                            det_user = mqtt_sec.get("Brokeruser") or mqtt_sec.get("brokeruser")
                            det_pass = mqtt_sec.get("Brokerpass") or mqtt_sec.get("brokerpass")
                            if det_host and not host:
                                host = str(det_host).strip()
                            if det_port:
                                try:
                                    port = int(det_port)
                                except ValueError:
                                    pass
                            if det_user and not user:
                                user = str(det_user).strip()
                            if det_pass and not password:
                                password = str(det_pass)
                            if user:
                                logger.info(f"Detected LoxBerry MQTT credentials from {cand} for user '{user}'")
                                break

                        # 2. Check mqttgateway.json structure: { "Main": { ... } } or root keys
                        main_sec = data.get("Main", data)
                        det_host = main_sec.get("brokeraddress") or main_sec.get("brokerhost")
                        det_port = main_sec.get("brokerport")
                        det_user = main_sec.get("brokeruser") or main_sec.get("user")
                        det_pass = main_sec.get("brokerpass") or main_sec.get("pass")
                        if det_host and not host:
                            host = str(det_host).strip()
                        if det_port:
                            try:
                                port = int(det_port)
                            except ValueError:
                                pass
                        if det_user and not user:
                            user = str(det_user).strip()
                        if det_pass and not password:
                            password = str(det_pass)
                        if user:
                            logger.info(f"Detected LoxBerry MQTT credentials from {cand} for user '{user}'")
                            break
                    except Exception as e:
                        logger.warning(f"Could not read MQTT config from {cand}: {e}")

        # Fallback to localhost if still empty
        if not host:
            host = "127.0.0.1"

        if ":" in host:
            parts = host.split(":", 1)
            host = parts[0]
            try:
                port = int(parts[1])
            except ValueError:
                port = 1883

        return {
            "host": host,
            "port": port,
            "user": user,
            "password": password,
        }

    def init_vicare(self):
        """Initialize PyViCare with user credentials and OAuth token."""
        if PyViCare is None:
            logger.error("PyViCare library is not installed in current environment!")
            return False

        user = (self.config.get("user") or "").strip()
        password = (self.config.get("pass") or "").strip()
        client_id = (self.config.get("apikey") or "").strip()

        if not user or not password or not client_id:
            logger.error("Viessmann credentials (user, pass, apikey) are missing in config.")
            return False

        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            logger.info("Initializing PyViCare session...")
            self.vicare = PyViCare()
            self.vicare.initWithCredentials(
                username=user,
                password=password,
                token_file=str(TOKEN_FILE),
                client_id=client_id,
            )
            self.quota.record_call()
            # Retrieve devices from PyViCare (devices attribute contains PyViCareDeviceConfig objects)
            raw_devices = getattr(self.vicare, "devices", None)
            if raw_devices is None and hasattr(self.vicare, "getDevices"):
                raw_devices = self.vicare.getDevices()
            if not raw_devices:
                raw_devices = []

            # Convert each PyViCareDeviceConfig to a typed device (e.g. HeatPump, GazBoiler) via asAutoDetectDevice()
            self.devices = []
            for d in raw_devices:
                dev_model = getattr(d, "device_model", getattr(d, "getModel", lambda: "Unknown")())
                dev_type = getattr(d, "device_type", getattr(d, "getDeviceType", lambda: "")())
                # Installation metadata is a snapshot and can be incorrectly
                # "Offline" even while the API returns fresh heating telemetry.
                api_status = getattr(d, "status", None)
                is_online = self._normalize_device_online_status(api_status)
                if hasattr(d, "asAutoDetectDevice"):
                    try:
                        typed_dev = d.asAutoDetectDevice()
                        # Attach metadata for easy access in poll loop
                        setattr(typed_dev, "_device_model", dev_model)
                        setattr(typed_dev, "_device_type", dev_type)
                        setattr(typed_dev, "_is_online", is_online)
                        setattr(typed_dev, "_raw_config", d)
                        self.devices.append(typed_dev)
                        logger.info(
                            "Initialized device: %s (%s) -> %s; API status=%r, online=%s",
                            dev_model, dev_type, type(typed_dev).__name__, api_status, is_online,
                        )
                    except Exception as ex:
                        logger.warning(f"Could not auto-detect typed device for {dev_model}: {ex}. Using raw device.")
                        self.devices.append(d)
                else:
                    self.devices.append(d)

            logger.info(f"Connected to Viessmann API. Found {len(self.devices)} device(s).")
            self.publish_heating_target_status(force=True)
            return True
        except PyViCareRateLimitError:
            logger.error("Viessmann API rate limit reached! Pausing requests.")
            return False
        except Exception as e:
            err_type = type(e).__name__
            if "InvalidCredentials" in err_type:
                logger.error(
                    f"Viessmann API Authentication failed ({err_type})! "
                    "Wichtig im Viessmann Developer Portal (developer.viessmann.com):\n"
                    "1. 'Redirect URIs' muss exakt lauten: vicare://oauth-callback/everest\n"
                    "2. 'Google reCAPTCHA' muss auf 'Disabled' stehen!\n"
                    "3. Client-ID, E-Mail und Passwort auf Tippfehler prüfen."
                )
                # Remove stale token file if it exists so next attempt starts clean
                if TOKEN_FILE.exists():
                    try:
                        TOKEN_FILE.unlink()
                        logger.info(f"Removed stale token file: {TOKEN_FILE}")
                    except Exception:
                        pass
            else:
                logger.error(f"Failed to connect to Viessmann API ({err_type}): {e}", exc_info=True)
            return False

    def init_mqtt(self):
        """Initialize MQTT connection and command listeners."""
        if mqtt is None:
            logger.error("paho-mqtt library is not installed!")
            return False

        settings = self.get_mqtt_settings()
        if not settings:
            logger.info("MQTT is disabled in configuration.")
            return True

        # Send MQTT DISCONNECT *while the network loop is still running*.
        # Stopping the loop first can leave an orphaned broker connection whose
        # Last Will later overwrites a fresh retained 'online' with 'offline'.
        if self.mqtt_client:
            old_client = self.mqtt_client
            self.mqtt_client = None
            try:
                old_client.disconnect()
            except Exception as exc:
                logger.debug("Disconnecting previous MQTT client failed: %s", exc)
            try:
                old_client.loop_stop()
            except Exception as exc:
                logger.debug("Stopping previous MQTT network loop failed: %s", exc)

        client_id = f"loxberry_vitoconnect_{os.getpid()}"

        # Support paho-mqtt v2 while maintaining compatibility with v1
        try:
            if hasattr(mqtt, "CallbackAPIVersion"):
                self.mqtt_client = mqtt.Client(
                    callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                    client_id=client_id,
                )
            else:
                self.mqtt_client = mqtt.Client(client_id=client_id)
        except Exception as e:
            logger.warning(f"MQTT client creation fallback: {e}")
            self.mqtt_client = mqtt.Client(client_id=client_id)

        user = settings.get("user")
        pwd = settings.get("password")
        if user:
            self.mqtt_client.username_pw_set(user, pwd)
            logger.info(f"MQTT using authentication for user '{user}'")
        else:
            logger.info("MQTT connecting without authentication (anonymous)")

        # The canonical daemon status is covered by the broker's Last Will.
        # On an unexpected disconnect it becomes retained "offline" automatically.
        # Configure the Will BEFORE connecting (MQTT allows only one Will topic).
        self.mqtt_client.will_set(
            f"{self.base_topic}/daemon/status", payload="offline", qos=1, retain=True
        )

        self.mqtt_client.on_connect = self._on_mqtt_connect
        self.mqtt_client.on_disconnect = self._on_mqtt_disconnect
        self.mqtt_client.on_message = self._on_mqtt_message

        try:
            logger.info(f"Connecting to MQTT Broker {settings['host']}:{settings['port']}...")
            self.mqtt_client.connect(settings["host"], settings["port"], keepalive=60)
            self.mqtt_client.loop_start()
            return True
        except Exception as e:
            logger.error(f"Could not connect to MQTT Broker: {e}")
            return False

    def _on_mqtt_connect(self, client, userdata, flags, rc, properties=None):
        rc_code = getattr(rc, "value", rc)
        if rc_code == 0:
            logger.info("Connected to MQTT Broker.")
            set_topic = f"{self.base_topic}/set/#"
            client.subscribe(set_topic)
            client.subscribe(f"{self.base_topic}/poll")
            client.subscribe(f"{self.base_topic}/get/config/poll_interval")  # legacy
            client.subscribe(f"{self.base_topic}/get/quota/poll_interval")
            logger.info(f"Subscribed to command topics: {set_topic} and poll interval get")
            # Publish retained online status at QoS 1; match the Last Will topic.
            self._publish_daemon_status(client, "online")
            # After os.execv(), confirm that a requested MQTT restart succeeded.
            # This is deliberately separate from the retained connection status.
            if os.environ.pop("VITOCONNECT_MQTT_RESTART_PENDING", None) == "1":
                self._publish_mqtt_restart_result(client, "restarted")
            # Immediate heartbeat on every successful MQTT (re)connect.
            self.publish_daemon_heartbeat(force=True)
            self.publish_poll_interval_status(force=True)
            self.publish_heating_target_status(force=True)
            # Clear retained values from previous versions so old effective
            # interval topics do not persist in the broker or Loxone MQTT tree.
            for branch in ("quota", "config"):
                self.publish(f"{self.base_topic}/{branch}/poll_interval_effective", "",
                             retain=True, force=True)
        else:
            err_hints = {
                1: "Connection refused: incorrect protocol version",
                2: "Connection refused: invalid client identifier",
                3: "Connection refused: server unavailable",
                4: "Connection refused: bad username or password",
                5: "Connection refused: not authorized (Bitte MQTT Gateway Benutzer/Passwort prüfen)",
                128: "Unspecified error",
                134: "Bad user name or password",
                135: "Not authorized (MQTT Broker verweigert Zugriff ohne gültige Zugangsdaten)",
            }
            hint = err_hints.get(rc_code, f"Return Code {rc_code}")
            logger.error(f"MQTT connect failed: {hint} (rc={rc_code})")
            if rc_code in [4, 5, 134, 135]:
                # Stop automatic reconnect loop hammering when credentials are unauthorized
                try:
                    client.disconnect()
                except Exception:
                    pass

    def _publish_daemon_status(self, client, status: str, wait: bool = False):
        """Publish retained daemon status and the backward-compatible /status alias.

        MQTT Last Will protects the canonical /daemon/status topic on unexpected
        disconnects. The legacy /status alias is updated on connection and clean
        shutdown only; after a crash it can retain the old "online" value.
        Migrate monitoring to /daemon/status plus /daemon/heartbeat.
        """
        for suffix in ("daemon/status", "status"):
            topic = f"{self.base_topic}/{suffix}"
            try:
                info = client.publish(topic, status, qos=1, retain=True)
                if info.rc != mqtt.MQTT_ERR_SUCCESS:
                    logger.warning("MQTT status publish to %s returned rc=%s", topic, info.rc)
                    continue
                self.last_published[topic] = status
                if wait:
                    # Confirm each offline message before stopping the network loop.
                    info.wait_for_publish(timeout=3)
            except Exception as exc:
                logger.warning("Could not publish MQTT daemon status %s to %s: %s", status, topic, exc)

    def _publish_mqtt_restart_result(self, client, result: str):
        """Publish a non-retained acknowledgement on the restart result topic."""
        try:
            client.publish(
                f"{self.base_topic}/daemon/restart_result",
                result, qos=1, retain=False,
            )
        except Exception as exc:
            logger.warning("Could not publish MQTT restart result %s: %s", result, exc)

    def _request_mqtt_restart(self, client, msg, payload: str):
        """Accept only deliberate, fresh restart commands from the MQTT broker."""
        if getattr(msg, "retain", False):
            logger.warning("Ignoring retained MQTT daemon restart command")
            self._publish_mqtt_restart_result(client, "ignored_retained")
            return
        if payload not in ("1", "restart"):
            logger.warning("Ignoring invalid MQTT daemon restart payload: %r", payload)
            self._publish_mqtt_restart_result(client, "invalid_payload")
            return
        if self._mqtt_restart_requested.is_set():
            logger.info("MQTT daemon restart already pending; ignoring duplicate")
            self._publish_mqtt_restart_result(client, "already_pending")
            return
        remaining = self._mqtt_restart_cooldown - (
            time.time() - self._last_mqtt_restart_at
        )
        if remaining > 0:
            logger.warning("MQTT daemon restart rejected by cooldown (%.0fs left)", remaining)
            self._publish_mqtt_restart_result(client, "cooldown")
            return
        logger.warning("MQTT daemon restart requested; main loop will restart process")
        self._mqtt_restart_requested.set()
        self._publish_mqtt_restart_result(client, "accepted")

    def publish_daemon_heartbeat(self, force: bool = False):
        """Publish a changing Unix timestamp independently of the Viessmann API."""
        client = self.mqtt_client
        if client is None:
            return
        try:
            if not client.is_connected():
                return
            if not force:
                # Self-heal a stale retained 'offline' left by a previous MQTT
                # session. This does not make the API or device appear online.
                self._publish_daemon_status(client, "online")
            self.publish(
                f"{self.base_topic}/daemon/heartbeat",
                int(time.time()), retain=True, force=True,
            )
        except Exception as exc:
            logger.warning("Daemon heartbeat publish failed: %s", exc)

    def _daemon_heartbeat_worker(self):
        """Keep reporting daemon liveness even when an API request is slow."""
        while not self._daemon_heartbeat_stop.wait(self.daemon_heartbeat_interval):
            self.publish_daemon_heartbeat()

    def start_daemon_heartbeat(self):
        """Start at most one background heartbeat worker."""
        if self._daemon_heartbeat_thread and self._daemon_heartbeat_thread.is_alive():
            return
        self._daemon_heartbeat_stop.clear()
        self._daemon_heartbeat_thread = threading.Thread(
            target=self._daemon_heartbeat_worker,
            name="vitoconnect-daemon-heartbeat",
            daemon=True,
        )
        self._daemon_heartbeat_thread.start()
        logger.info("MQTT daemon heartbeat enabled (every %ss)", self.daemon_heartbeat_interval)

    def stop_daemon_heartbeat(self):
        """Stop heartbeat before publishing the final offline state."""
        self._daemon_heartbeat_stop.set()
        if self._daemon_heartbeat_thread and self._daemon_heartbeat_thread.is_alive():
            self._daemon_heartbeat_thread.join(timeout=3)

    def _on_mqtt_disconnect(self, client, userdata, flags_or_rc, rc=None, properties=None):
        actual_rc = rc if rc is not None else flags_or_rc
        rc_code = getattr(actual_rc, "value", actual_rc)
        if rc_code != 0:
            logger.warning(f"MQTT connection lost (rc={rc_code}). Watchdog will attempt reconnect.")

    def _on_mqtt_message(self, client, userdata, msg):
        try:
            topic = msg.topic
            payload = msg.payload.decode("utf-8", errors="replace").strip()
            logger.info(f"Received MQTT command on {topic}: {payload}")

            if topic == f"{self.base_topic}/poll":
                self.force_poll = True
                return

            # Service management is local. Never route restart to the Viessmann
            # API; it would be interpreted as a heating feature command.
            if topic == f"{self.base_topic}/set/daemon/restart":
                self._request_mqtt_restart(client, msg, payload)
                return

            # Polling interval is a local daemon setting, not a Viessmann API
            # feature. Handle it before generic feature command routing.
            if topic in (
                f"{self.base_topic}/get/quota/poll_interval",
                f"{self.base_topic}/get/config/poll_interval",
            ):
                self.publish_poll_interval_status(force=True)
                return
            if topic in (
                f"{self.base_topic}/set/quota/poll_interval",
                f"{self.base_topic}/set/config/poll_interval",
            ):
                # Commands must not be replayed automatically from retained MQTT.
                if getattr(msg, "retain", False):
                    logger.warning("Ignoring retained poll interval set command")
                    return
                self.set_poll_interval(payload)
                return

            prefix = f"{self.base_topic}/set/"
            if topic.startswith(prefix):
                subtopic = topic[len(prefix):]
                self.handle_command(subtopic, payload)
        except Exception as e:
            logger.error(f"Unhandled exception in MQTT message handler: {e}", exc_info=True)

    def safe_prop(self, target, prop_name: str, default=None):
        """Safely retrieve a property/attribute without raising API/network exceptions."""
        try:
            return getattr(target, prop_name, default)
        except Exception as e:
            logger.debug(f"Property lookup error ({prop_name}): {e}")
            return default

    @staticmethod
    def _numeric_or_zero(value, command_name: str, allow_empty_zero: bool = True) -> float:
        """Normalize numeric MQTT inputs, rejecting empty temperature setpoints.

        Empty string is converted to 0.0 only for explicitly allowed actions.
        For temperature setpoints, a missing numeric value must NOT trigger a
        Viessmann API request (0 °C can be invalid). Schedules/modes are separate.
        """
        if isinstance(value, str) and not value.strip():
            if not allow_empty_zero:
                raise ValueError(f"Empty numeric setpoint for {command_name}; write skipped")
            logger.warning(
                "Empty numeric command value for %s interpreted as 0.0; "
                "verify that a zero setpoint is intentional and supported",
                command_name,
            )
            return 0.0
        result = float(value)
        if not math.isfinite(result):
            raise ValueError(f"Non-finite numeric command value for {command_name}: {value!r}")
        return result

    @staticmethod
    def _is_validated_schedule_feature(feature_name: str) -> bool:
        """Only validate heating-circuit and DHW schedule write commands."""
        return (
            feature_name == "heating.dhw.schedule"
            or bool(re.fullmatch(r"heating\.circuits\.\d+\.heating\.schedule", feature_name))
        )

    def _validate_schedule_write(self, feature_name: str, payload):
        """Return a validated setSchedule API payload, or raise ValueError.

        Accept a raw Viessmann weekday schedule or {'newSchedule': schedule}.
        Partial weekday updates are valid, but an entirely empty schedule is
        rejected to avoid accidental clearing after empty/invalid Loxone text.
        API-specific modes, resolution and maxEntries are checked against the
        feature metadata cached during ordinary polling when available.
        DHW follows this installation's simpler one-window-per-day profile:
        mode 'on', position 0, and a 10-minute time grid (unless API metadata
        explicitly provides a different time resolution).
        """
        if not isinstance(payload, dict):
            raise ValueError("schedule payload must be a JSON object")
        if "newSchedule" in payload:
            if set(payload) != {"newSchedule"}:
                raise ValueError("newSchedule wrapper must not contain unrelated keys")
            schedule = payload["newSchedule"]
        else:
            schedule = payload

        if not isinstance(schedule, dict) or not schedule:
            raise ValueError("newSchedule must contain at least one weekday")
        valid_days = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        unknown_days = set(schedule) - valid_days
        if unknown_days:
            raise ValueError(f"unknown schedule weekday(s): {', '.join(sorted(map(str, unknown_days)))}")

        is_dhw = feature_name == "heating.dhw.schedule"
        constraints = self._schedule_constraints.get(feature_name, {})
        if not isinstance(constraints, dict):
            constraints = {}
        allowed_modes = constraints.get("modes")
        allowed_modes = set(allowed_modes) if isinstance(allowed_modes, list) and all(
            isinstance(mode, str) for mode in allowed_modes
        ) else None
        max_entries = constraints.get("maxEntries")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            max_entries = None
        resolution = constraints.get("resolution")
        if isinstance(resolution, bool) or not isinstance(resolution, int) or resolution <= 0:
            resolution = None

        if is_dhw and resolution is None:
            resolution = 10

        overlap_allowed = constraints.get("overlapAllowed", False)
        num_periods = 0

        def parse_minute(t, *, end=False):
            if not isinstance(t, str) or not re.fullmatch(r"\d{2}:\d{2}", t):
                raise ValueError(f"invalid schedule time {t!r}; expected HH:MM")
            h, m = map(int, t.split(":"))
            if h == 24 and m == 0 and end:
                return 1440
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError(f"invalid schedule time {t!r}")
            return h * 60 + m

        for day, entries in schedule.items():
            if not isinstance(entries, list):
                raise ValueError(f"{day} must be a list of time periods")
            if max_entries is not None and len(entries) > max_entries:
                raise ValueError(f"{day} has {len(entries)} entries; API allows {max_entries}")
            if len(entries) > 32:
                raise ValueError(f"{day} has an unreasonable number of periods")
            time_ranges = []
            positions = []
            for i, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    raise ValueError(f"{day}[{i}] must be an object")
                required = {"start", "end", "mode", "position"}
                missing = required - set(entry)
                if missing:
                    raise ValueError(f"{day}[{i}] missing: {', '.join(sorted(missing))}")
                start = parse_minute(entry["start"])
                end = parse_minute(entry["end"], end=True)
                if end <= start:
                    raise ValueError(f"{day}[{i}] must end after it starts")
                if resolution and (start % resolution != 0 or end % resolution != 0):
                    raise ValueError(f"{day}[{i}] times must use {resolution}-minute increments")
                mode = entry["mode"]
                if not isinstance(mode, str) or not mode.strip() or mode != mode.strip():
                    raise ValueError(f"{day}[{i}] needs a nonempty schedule mode")
                # Reject common placeholder/error values even if the API did
                # not publish a mode allowlist; never forward them as modes.
                if re.search(r"(?i)\b(?:undefined|unknown|invalid|placeholder|error|nan|null|none)\b", mode):
                    raise ValueError(f"{day}[{i}] contains a placeholder/error mode")
                if allowed_modes is not None and mode not in allowed_modes:
                    raise ValueError(f"{day}[{i}] mode {mode!r} is not allowed by API; expected {sorted(allowed_modes)}")
                position = entry["position"]
                if type(position) is not int or position < 0:
                    raise ValueError(f"{day}[{i}] position must be a nonnegative integer")
                positions.append(position)
                time_ranges.append((start, end))
                num_periods += 1
            if sorted(positions) != list(range(len(entries))):
                raise ValueError(f"{day}: positions must be unique, starting at 0 without gaps")
            if not overlap_allowed:
                sorted_ranges = sorted(time_ranges)
                for (prev_start, prev_end), (curr_start, curr_end) in zip(sorted_ranges, sorted_ranges[1:]):
                    if curr_start < prev_end:
                        raise ValueError(f"{day}: overlapping periods are not allowed")
        if num_periods == 0:
            raise ValueError("schedule has no time periods; refusing potentially destructive empty update")
        return {"newSchedule": schedule}

    @staticmethod
    def _parse_one_time_charge_action(value, explicit_action=None):
        """Normalize DHW one-time charge input; never treat typos as 'stop'.

        Supports the legacy start/stop/1/0 payloads and Viessmann's
        activate/deactivate feature action suffixes.
        """
        if isinstance(value, dict):
            if not value and explicit_action in ("activate", "deactivate"):
                return explicit_action  # Empty API payload for explicit /activate or /deactivate.
            if set(value) != {"active"}:
                raise ValueError("oneTimeCharge JSON must contain only 'active'")
            value = value["active"]
        if isinstance(value, bool):
            text = "1" if value else "0"
        elif isinstance(value, (int, float)) and value in (0, 1):
            text = str(int(value))
        else:
            text = str(value).strip().lower()

        on_values = ("1", "start", "true", "on", "activate")
        off_values = ("0", "stop", "false", "off", "deactivate")
        if explicit_action in ("activate", "deactivate") and text in ("", "{}"):
            return explicit_action
        if text in on_values:
            action = "activate"
        elif text in off_values:
            action = "deactivate"
        else:
            raise ValueError(
                "Invalid DHW oneTimeCharge value; expected 1/start/on/true or 0/stop/off/false"
            )
        if explicit_action in ("activate", "deactivate") and action != explicit_action:
            raise ValueError("DHW oneTimeCharge topic action conflicts with the payload")
        return action

    def _publish_one_time_charge_result(self, ok, action, detail):
        """Report API dispatch outcome; not a confirmation of physical DHW heating."""
        result = {
            "ok": bool(ok),
            "action": action,
            "detail": detail,
            "timestamp": datetime.now().isoformat(),
        }
        self.publish(
            f"{self.base_topic}/commands/dhw/one_time_charge/result",
            json.dumps(result, ensure_ascii=False), force=True,
        )

    def _execute_one_time_charge(self, device, value, explicit_action=None):
        """Perform the correct PyViCare 'activate'/'deactivate' action."""
        action = None
        try:
            if isinstance(value, str):
                try:
                    decoded = json.loads(value)
                except (ValueError, TypeError):
                    decoded = value
            else:
                decoded = value
            action = self._parse_one_time_charge_action(decoded, explicit_action)
            logger.info("DHW one-time charge: sending %s action to Viessmann API", action)
            raw_cfg = getattr(device, "_raw_config", None)
            if action == "activate":
                methods = ("activateOneTimeCharge", "activateDomesticHotWaterOneTimeCharge")
            else:
                methods = ("deactivateOneTimeCharge", "deactivateDomesticHotWaterOneTimeCharge")

            for name in methods:
                method = getattr(device, name, None)
                if callable(method):
                    method()
                    break
            else:
                if raw_cfg is None or not hasattr(raw_cfg, "service"):
                    raise AttributeError("Device has no DHW one-time charge API action")
                raw_cfg.service.setProperty(
                    raw_cfg.accessor, "heating.dhw.oneTimeCharge", action, {}
                )
            self.quota.record_call()
            self.force_poll = True
            self._publish_one_time_charge_result(True, action, "api_command_completed")
            logger.info("DHW one-time charge %s API call completed; checking state on next poll", action)
        except Exception as exc:
            self._publish_one_time_charge_result(False, action, f"{type(exc).__name__}: {exc}")
            raise

    def handle_command(self, subtopic: str, value: str):
        """Execute command via PyViCare with full error shielding."""
        try:
            # Always report unavailable-device/cooldown errors for DHW commands,
            # instead of silently ignoring them without an MQTT result.
            is_one_time_charge = "oneTimeCharge" in subtopic or "one_time_charge" in subtopic
            if not self.devices:
                logger.warning("No active device to handle command.")
                if is_one_time_charge:
                    self._publish_one_time_charge_result(False, None, "no_active_device")
                return

            if getattr(self, "rate_limit_until", 0) > time.time():
                remaining = int(self.rate_limit_until - time.time())
                logger.warning(f"Viessmann API rate limit cooldown active ({remaining}s remaining). Command '{subtopic}' rejected.")
                if is_one_time_charge:
                    self._publish_one_time_charge_result(False, None, f"api_rate_limit_cooldown_{remaining}s")
                return

            parts = [p for p in subtopic.strip("/").split("/") if p]
            if not parts:
                return

            # Device indices are discovery-order dependent. A previous run's
            # device_1 referred to a Zigbee endpoint, NOT to the Vitocal.
            explicit_idx = None
            if parts[0].startswith("device_"):
                match = re.fullmatch(r"device_(\d+)", parts[0])
                if match is None:
                    logger.warning("Invalid device target in command '%s'", subtopic)
                    if is_one_time_charge:
                        self._publish_one_time_charge_result(False, None, "invalid_device_prefix")
                    return
                explicit_idx = int(match.group(1))
                parts = parts[1:]
            elif parts[0] == "device":
                if len(parts) < 2 or not parts[1].isdigit():
                    logger.warning("Invalid device target in command '%s'", subtopic)
                    if is_one_time_charge:
                        self._publish_one_time_charge_result(False, None, "invalid_device_prefix")
                    return
                explicit_idx = int(parts[1])
                parts = parts[2:]
            if not parts:
                logger.warning("Empty command after device prefix: '%s'", subtopic)
                if is_one_time_charge:
                    self._publish_one_time_charge_result(False, None, "empty_command")
                return

            heating_write = self._is_heating_command_parts(parts)
            if explicit_idx is not None:
                if explicit_idx >= len(self.devices):
                    logger.error("Unknown device index %s for command '%s'", explicit_idx, subtopic)
                    if is_one_time_charge:
                        self._publish_one_time_charge_result(False, None, "invalid_device_index")
                    return
                target_index, target_device = explicit_idx, self.devices[explicit_idx]
                if heating_write and not self._is_heating_write_target(target_device):
                    model, dev_type, dev_id = self._heating_target_details(target_device)
                    logger.error(
                        "Heating write BLOCKED: device_%d is not the heating appliance "
                        "(model=%s type=%s id=...%s); use the unprefixed /set/ topic",
                        target_index, model, dev_type, dev_id[-6:] if dev_id else "?",
                    )
                    if is_one_time_charge:
                        self._publish_one_time_charge_result(False, None, "invalid_heating_target")
                    return
            elif heating_write:
                target_index, target_device = self._select_primary_heating_write_target()
                if target_device is None:
                    logger.error("Heating write BLOCKED: no valid heating device for '%s'", subtopic)
                    if is_one_time_charge:
                        self._publish_one_time_charge_result(False, None, "no_heating_target")
                    return
            else:
                # Preserve the legacy default for non-heating features.
                target_index, target_device = 0, self.devices[0]
                for i, candidate in enumerate(self.devices):
                    if (self.safe_prop(candidate, "circuits", None)
                            or hasattr(candidate, "setDomesticHotWaterTemperature")
                            or hasattr(candidate, "activateOneTimeCharge")
                            or hasattr(candidate, "setDomesticHotWaterTargetTemperature")):
                        target_index, target_device = i, candidate
                        break

            if heating_write:
                model, dev_type, dev_id = self._heating_target_details(target_device)
                logger.info(
                    "Heating write target: device_%d model=%s type=%s id=...%s command=%s",
                    target_index, model, dev_type, dev_id[-6:] if dev_id else "?", subtopic,
                )
            device = target_device
            sub = "/".join(parts)

            # Support both legacy DHW MQTT commands and Viessmann feature paths
            # used by HTTP-to-MQTT bridges. Never route oneTimeCharge to setMode.
            onetime_path = sub.replace(".", "/")
            onetime_match = re.fullmatch(
                r"(?:features/)?heating/dhw/oneTimeCharge"
                r"(?:/(active|setActive|activate|deactivate))?",
                onetime_path,
            )
            if sub == "dhw/one_time_charge" or onetime_match:
                explicit_action = (onetime_match.group(1) if onetime_match else None)
                if explicit_action not in ("activate", "deactivate"):
                    explicit_action = None
                self._execute_one_time_charge(device, value, explicit_action)
                return
            
            # e.g. circuit_0/normal_temperature or circuit/0/normal_temperature
            if "circuit" in parts[0] or (len(parts) > 1 and parts[0] == "circuit"):
                circuit_idx = 0
                if "_" in parts[0]:
                    try:
                        circuit_idx = int(parts[0].split("_")[1])
                    except ValueError:
                        pass
                elif len(parts) > 1 and parts[1].isdigit():
                    circuit_idx = int(parts[1])
                    parts = [parts[0]] + parts[2:]

                circuits = self.safe_prop(device, "circuits", []) or []
                if circuit_idx < len(circuits):
                    circuit = circuits[circuit_idx]
                    cmd = parts[-1]
                    if cmd in ["target_temperature", "normal_temperature", "normal"]:
                        temp = self._numeric_or_zero(value, subtopic, allow_empty_zero=False)
                        logger.info(f"Setting Circuit {circuit_idx} normal temperature to {temp}°C")
                        self._set_circuit_program_temperature(device, circuit, circuit_idx, "normal", temp)
                    elif cmd in ["comfort_temperature", "comfort"]:
                        temp = self._numeric_or_zero(value, subtopic, allow_empty_zero=False)
                        logger.info(f"Setting Circuit {circuit_idx} comfort temperature to {temp}°C")
                        self._set_circuit_program_temperature(device, circuit, circuit_idx, "comfort", temp)
                    elif cmd in ["reduced_temperature", "reduced"]:
                        temp = self._numeric_or_zero(value, subtopic, allow_empty_zero=False)
                        logger.info(f"Setting Circuit {circuit_idx} reduced temperature to {temp}°C")
                        self._set_circuit_program_temperature(device, circuit, circuit_idx, "reduced", temp)
                    elif cmd in ["mode", "operating_mode"]:
                        logger.info(f"Setting Circuit {circuit_idx} mode to {value}")
                        circuit.setMode(value)
                    self.quota.record_call()
                    self.force_poll = True
                    return

            # DHW temperature commands; one-time-charge is handled above.
            if sub in ("dhw/target_temperature", "dhw/temperature"):
                raw_cfg = getattr(device, "_raw_config", None)
                if sub in ("dhw/target_temperature", "dhw/temperature"):
                    temp = self._numeric_or_zero(value, subtopic, allow_empty_zero=False)
                    logger.info(f"Setting DHW target temperature to {temp}°C")
                    if hasattr(device, "setDomesticHotWaterTemperature"):
                        device.setDomesticHotWaterTemperature(temp)
                    elif hasattr(device, "setDomesticHotWaterTargetTemperature"):
                        device.setDomesticHotWaterTargetTemperature(temp)
                    else:
                        # Fallback for HeatPump or devices where PyViCare lacks helper method
                        if raw_cfg and hasattr(raw_cfg, "service"):
                            raw_cfg.service.setProperty(raw_cfg.accessor, "heating.dhw.temperature.main", "setTargetTemperature", {"temperature": temp})
                    self.quota.record_call()
                    self.force_poll = True
                    return
            # Generic Feature Commands: e.g. features/heating/... or heating/dhw/pumps/circulation/schedule
            feat_sub = sub
            if "features/" in feat_sub:
                feat_sub = feat_sub.split("features/", 1)[1]

            if "features/" in sub or feat_sub.startswith("heating/") or feat_sub.startswith("ventilation/") or "schedule" in feat_sub or "curve" in feat_sub:
                feat_parts = [p for p in feat_sub.split("/") if p]
                action = (
                    feat_parts[-1]
                    if len(feat_parts) > 1 and (feat_parts[-1].startswith("set") or feat_parts[-1] in ("activate", "deactivate"))
                    else None
                )
                feat_name = ".".join(feat_parts[:-1]) if action else ".".join(feat_parts)
                
                # Check if payload is json or primitive
                payload_val = value
                try:
                    payload_val = json.loads(value)
                except Exception:
                    pass

                # A DHW hysteresis feature has three distinct actions. The property
                # alone is NOT a Viessmann command; do not infer setTargetTemperature.
                hysteresis_feature = "heating.dhw.temperature.hysteresis"
                hysteresis_actions = {
                    "value": "setHysteresis",
                    "switchOnValue": "setHysteresisSwitchOnValue",
                    "switchOffValue": "setHysteresisSwitchOffValue",
                }
                if not action and feat_name.startswith(hysteresis_feature + "."):
                    prop_name = feat_name[len(hysteresis_feature) + 1:]
                    action = hysteresis_actions.get(prop_name)
                    if action:
                        feat_name = hysteresis_feature

                if feat_name == hysteresis_feature and not action:
                    logger.warning(
                        "Ambiguous DHW hysteresis command '%s': specify "
                        "/setHysteresis, /setHysteresisSwitchOnValue or "
                        "/setHysteresisSwitchOffValue in the MQTT topic.",
                        subtopic,
                    )
                    return

                # Infer action for other features if not specified
                if not action:
                    if "schedule" in feat_name:
                        action = "setSchedule"
                    elif (
                        ".operating.programs." in feat_name
                        and feat_name.rsplit(".", 1)[-1] in (
                            "normal", "reduced", "comfort",
                            "normalCooling", "reducedCooling", "comfortCooling",
                        )
                    ):
                        # Circuit program temperatures use setTemperature,
                        # not setMode or DHW's setTargetTemperature.
                        action = "setTemperature"
                    elif "temperature" in feat_name or feat_name.endswith(".main") or feat_name.endswith(".top"):
                        action = "setTargetTemperature"
                    elif "mode" in feat_name:
                        action = "setMode"
                    else:
                        action = "setMode"

                # Infer payload structure for Viessmann API commands
                if action == "setSchedule":
                    if self._is_validated_schedule_feature(feat_name):
                        try:
                            payload_val = self._validate_schedule_write(feat_name, payload_val)
                        except ValueError as validation_error:
                            logger.warning(
                                "Schedule write rejected before Viessmann API (%s): %s",
                                feat_name, validation_error,
                            )
                            return
                        # Prevent duplicate POSTs triggered by the same Loxone
                        # computation event; deliberate later updates are allowed.
                        schedule_key = (id(device), feat_name)
                        canonical_json = json.dumps(payload_val, sort_keys=True, separators=(",", ":"))
                        previous = self._last_schedule_write.get(schedule_key)
                        if previous and previous[0] == canonical_json and time.monotonic() - previous[1] < 15:
                            logger.info("Suppressing duplicate schedule write within 15s for %s", feat_name)
                            return
                    elif isinstance(payload_val, dict) and "newSchedule" not in payload_val:
                        payload_val = {"newSchedule": payload_val}
                elif action == "setTemperature":
                    if isinstance(payload_val, dict):
                        for key in ("targetTemperature", "temperature"):
                            if key in payload_val:
                                payload_val[key] = self._numeric_or_zero(
                                    payload_val[key], f"{feat_name}/{action}/{key}",
                                    allow_empty_zero=False,
                                )
                    else:
                        payload_val = {
                            "targetTemperature": self._numeric_or_zero(payload_val, f"{feat_name}/{action}", allow_empty_zero=False)
                        }
                elif action == "setTargetTemperature":
                    if isinstance(payload_val, dict):
                        for key in ("temperature", "targetTemperature"):
                            if key in payload_val:
                                payload_val[key] = self._numeric_or_zero(
                                    payload_val[key], f"{feat_name}/{action}/{key}",
                                    allow_empty_zero=False,
                                )
                    else:
                        payload_val = {
                            "temperature": self._numeric_or_zero(payload_val, f"{feat_name}/{action}", allow_empty_zero=False)
                        }
                elif action in (
                    "setHysteresis",
                    "setHysteresisSwitchOnValue",
                    "setHysteresisSwitchOffValue",
                ):
                    # PyViCare expects the parameter "hysteresis" (Kelvin), not
                    # "temperature". Accept a number or {"hysteresis": number}.
                    raw_hysteresis = (
                        payload_val.get("hysteresis")
                        if isinstance(payload_val, dict)
                        else payload_val
                    )
                    payload_val = {"hysteresis": self._numeric_or_zero(raw_hysteresis, f"{feat_name}/{action}")}
                elif action == "setCurve" and isinstance(payload_val, dict):
                    # A curve requires multiple parameters: normalize numeric fields
                    # independently, but never invent missing parameters.
                    for key in ("slope", "shift", "level", "offset"):
                        if key in payload_val:
                            payload_val[key] = self._numeric_or_zero(
                                payload_val[key], f"{feat_name}/{action}/{key}"
                            )
                elif action == "setMode":
                    if not isinstance(payload_val, dict):
                        payload_val = {"mode": str(payload_val)}
                elif action in ("activate", "deactivate"):
                    if not isinstance(payload_val, dict):
                        payload_val = {}

                raw_cfg = getattr(device, "_raw_config", None)
                if raw_cfg and hasattr(raw_cfg, "service"):
                    logger.info(f"Setting raw feature {feat_name} via action {action} with value {payload_val}")
                    raw_cfg.service.setProperty(raw_cfg.accessor, feat_name, action, payload_val)
                    if action == "setSchedule" and self._is_validated_schedule_feature(feat_name):
                        self._last_schedule_write[(id(device), feat_name)] = (canonical_json, time.monotonic())
                    self.quota.record_call()
                    self.force_poll = True
                    return

            logger.warning(f"Unrecognized command subtopic: {subtopic}")
        except PyViCareRateLimitError:
            logger.warning(f"Viessmann API rate limit hit while executing '{subtopic}'! Entering 120s cooldown.")
            self.rate_limit_until = time.time() + 120
        except ValueError as e:
            # Local input validation failure: do not call the Viessmann API.
            logger.warning("Command rejected before Viessmann API (%s): %s", subtopic, e)
        except Exception as e:
            logger.error(f"Error executing command '{subtopic}' with value '{value}': {e}", exc_info=True)

    def _set_circuit_program_temperature(self, device, circuit, circuit_idx, program: str, temp: float):
        """Set circuit operating program temperature across PyViCare versions and device types."""
        cap = program.capitalize()
        fn = getattr(circuit, f"set{cap}Temperature", None)
        if callable(fn):
            fn(temp)
            return

        fn = getattr(circuit, "setProgramTemperature", None)
        if callable(fn):
            fn(program, temp)
            return

        fn = getattr(circuit, f"set{cap}TargetTemperature", None)
        if callable(fn):
            fn(temp)
            return

        c_id = getattr(circuit, "circuit", circuit_idx)
        raw_cfg = getattr(device, "_raw_config", None)
        if raw_cfg and hasattr(raw_cfg, "service"):
            raw_cfg.service.setProperty(
                raw_cfg.accessor,
                f"heating.circuits.{c_id}.operating.programs.{program}",
                "setTemperature",
                {"targetTemperature": temp},
            )
            return

        raise AttributeError(f"Circuit {circuit_idx} does not support setting '{program}' temperature")

    def publish(self, topic: str, payload, retain=False, force=False):
        """Publish value to MQTT with Change-Detection. Only records last_published if publish succeeded."""
        if not self.mqtt_client:
            return

        str_val = str(payload)
        last_val = self.last_published.get(topic)

        if not force and last_val == str_val:
            return  # No change, skip

        try:
            res = self.mqtt_client.publish(topic, str_val, qos=0, retain=retain)
            # Check publish status: in paho-mqtt, res.rc indicates if message was successfully queued
            rc = getattr(res, "rc", mqtt.MQTT_ERR_SUCCESS if mqtt else 0)
            if rc == (mqtt.MQTT_ERR_SUCCESS if mqtt else 0):
                self.last_published[topic] = str_val
            else:
                logger.warning(f"MQTT publish to {topic} returned rc={rc}")
        except Exception as e:
            logger.error(f"Error publishing to {topic}: {e}")

    def safe_get(self, target, method_name=None, default=None):
        """Safely execute a method on an object or call a function, catching unsupported features and missing attributes."""
        try:
            if method_name is not None:
                func = getattr(target, method_name, None)
                if func is None or not callable(func):
                    return default
            else:
                func = target
                if func is None or not callable(func):
                    return default
            val = func()
            return val if val is not None else default
        except (PyViCareNotSupportedFeatureError, AttributeError):
            return default
        except Exception as e:
            logger.debug(f"Feature lookup exception ({method_name or target}): {e}")
            return default

    def get_property_constraints(
        self,
        entity,
        prop_name: str,
        cmd_name=("setTargetTemperature", "setTemperature"),
        param_name=("targetTemperature", "temperature"),
        default_range: str = "10 - 30 °C",
    ) -> str:
        """Extract constraints (min/max range, step, unit, enum) dynamically from Viessmann API property schema."""
        try:
            prop = entity.getProperty(prop_name)
            if isinstance(prop, dict):
                commands = prop.get("commands", {})
                if not isinstance(commands, dict):
                    return default_range
                cmd_candidates = (cmd_name,) if isinstance(cmd_name, str) else tuple(cmd_name)
                param_candidates = (param_name,) if isinstance(param_name, str) else tuple(param_name)

                ordered_cmds = [c for c in cmd_candidates if c in commands]
                ordered_cmds.extend(c for c in commands if c not in ordered_cmds)

                for c_key in ordered_cmds:
                    cmd_obj = commands.get(c_key, {})
                    params = cmd_obj.get("params", {}) if isinstance(cmd_obj, dict) else {}
                    if not isinstance(params, dict):
                        continue
                    ordered_params = [p for p in param_candidates if p in params]
                    ordered_params.extend(p for p in params if p not in ordered_params)

                    for p_key in ordered_params:
                        param_spec = params.get(p_key, {})
                        constraints = param_spec.get("constraints", {}) if isinstance(param_spec, dict) else {}
                        if not isinstance(constraints, dict):
                            continue
                        if "min" in constraints and "max" in constraints:
                            unit_str = f" {constraints.get('unit', '°C')}"
                            step_str = f" (Schritt {constraints.get('stepping')})" if "stepping" in constraints else ""
                            return f"{constraints['min']} - {constraints['max']}{unit_str}{step_str}"
                        elif "enum" in constraints:
                            return ", ".join(str(e) for e in constraints["enum"])
        except Exception:
            pass
        return default_range

    _HEATING_MODEL_KEYWORDS = (
        "vitocal", "vitodens", "vitocrossal", "vitoladens", "vitopend",
        "vitovalor", "vitoligno", "vscot", "scotho", "cu401", "e3_vito",
    )
    _HEATING_TYPES = (
        "heating", "boiler", "heatpump", "hybrid", "gazboiler", "oilboiler", "pellet",
    )
    _HEATING_CLASS_NAMES = (
        "HeatPump", "GazBoiler", "OilBoiler", "PelletBurner", "Hybrid", "HeatingDevice",
    )

    @staticmethod
    def _heating_target_details(device):
        """Return the model, type and *actual API device ID* used by PyViCare.

        A PyViCare asAutoDetectDevice() result can expose heating methods even
        when its accessor targets an unrelated Zigbee controller. Therefore
        heating-method presence is not an adequate routing check.
        """
        raw = getattr(device, "_raw_config", None) or device
        model = str(getattr(device, "_device_model", None)
                    or getattr(raw, "device_model", "") or "").strip()
        dev_type = str(getattr(device, "_device_type", None)
                       or getattr(raw, "device_type", "") or "").strip().casefold()
        accessor = getattr(raw, "accessor", None) or getattr(device, "accessor", None)
        dev_id = ""
        get_id_fn = getattr(raw, "getId", None)
        for candidate_val in (
            getattr(accessor, "device_id", None),
            getattr(accessor, "id", None),
            getattr(raw, "device_id", None),
            getattr(raw, "id", None),
            get_id_fn() if callable(get_id_fn) else None,
            getattr(device, "device_id", None),
            getattr(device, "id", None),
        ):
            if candidate_val is not None:
                s = str(candidate_val).strip()
                if s != "":
                    dev_id = s
                    break
        return model, dev_type, dev_id

    @classmethod
    def _is_heating_write_target(cls, device):
        """Fail closed for Zigbee, TCU and unidentifiable API write targets."""
        model, dev_type, dev_id = cls._heating_target_details(device)
        model_lower = model.casefold()
        dev_id_lower = dev_id.casefold()
        # Reject Zigbee, TCU, gateway and non-heating auxiliary devices.
        if dev_id_lower.startswith("zigbee-"):
            return False
        if ("zigbee" in dev_type or "zigbee" in model_lower
                or dev_type in ("tcu", "gateway", "vitoconnect", "systemcontroller",
                                "roomcontrol", "ventilation", "electricitystorage", "repeater")
                or "tcu" in model_lower or "gateway" in model_lower):
            return False
        is_heating_appliance = (
            dev_type in cls._HEATING_TYPES
            or any(k in model_lower for k in cls._HEATING_MODEL_KEYWORDS)
            or type(device).__name__ in cls._HEATING_CLASS_NAMES
        )
        if not dev_id:
            return is_heating_appliance and bool(model_lower or dev_type)
        return is_heating_appliance

    def _select_primary_heating_write_target(self):
        """Select physical heater without relying on discovery/device ordering."""
        candidates = [
            (i, device, self._heating_target_details(device))
            for i, device in enumerate(self.devices)
            if self._is_heating_write_target(device)
        ]
        if not candidates:
            return None, None
        candidates.sort(key=lambda item: (
            0 if item[2][1] in ("heating", "boiler", "heatpump", "hybrid") else 1,
            0 if any(k in item[2][0].casefold() for k in self._HEATING_MODEL_KEYWORDS) else 1,
            item[0],
        ))
        return candidates[0][0], candidates[0][1]

    @staticmethod
    def _is_heating_command_parts(parts):
        """Apply strict heater-only checks to heating/DHW commands, not others."""
        sub = "/".join(parts).replace(".", "/").casefold()
        return sub.startswith(("heating/", "features/heating/", "dhw/", "circuit_", "circuit/"))

    def publish_heating_target_status(self, force=False):
        """Expose the selected write TARGET, not Viessmann write availability.

        Publish retained model and local index as a diagnostic only; API write
        readiness is not implied by choosing a valid heating device.
        """
        idx, device = self._select_primary_heating_write_target()
        model = self._heating_target_details(device)[0] if device is not None else "unavailable"
        self.publish(f"{self.base_topic}/api/target_model", model, retain=True, force=force)
        self.publish(f"{self.base_topic}/api/target_device_index",
                     idx if idx is not None else -1, retain=True, force=force)

    @classmethod
    def _primary_device_priority(cls, device) -> int:
        """Prefer the actual heating device to TCU/communication controllers.

        Viessmann does not guarantee installation-device ordering; a TCU may
        appear before the boiler/heat pump. This ranking affects ONLY the
        generic /device/* alias, not numbered or existing per-device topics.
        """
        dev_type = str(getattr(device, "_device_type", getattr(device, "device_type", "")) or "").casefold()
        model = str(getattr(device, "_device_model", getattr(device, "device_model", "")) or "").casefold()
        if dev_type in cls._HEATING_TYPES or any(k in model for k in cls._HEATING_MODEL_KEYWORDS):
            return 0
        if dev_type in ("ventilation", "electricitystorage", "roomcontrol", "watersoftener"):
            return 1
        if dev_type in ("tcu", "vitoconnect", "systemcontroller", "gateway"):
            return 4
        if "tcu" in model or "gateway" in model:
            return 4
        return 2

    @staticmethod
    def _normalize_device_online_status(value):
        """Normalize Viessmann installation-device status without assuming unknown = online.

        The API normally returns 'Online'/'Offline', but other spellings and
        missing values are possible. Return None if the status is unknown.
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().casefold()
            if normalized in ("online", "connected", "true", "1"):
                return True
            if normalized in ("offline", "disconnected", "false", "0"):
                return False
        return None

    @staticmethod
    def _has_fresh_device_telemetry(feature, now_epoch: float, max_age_seconds: int) -> bool:
        """Identify a recently updated sensor value from ALREADY fetched feature data.

        The installation's Online/Offline flag can be wrong or stale. A fresh
        feature timestamp from a real sensor is independent positive evidence,
        but an old timestamp must never be treated as proof of availability.
        Does not trigger any additional Viessmann API requests.
        """
        if not isinstance(feature, dict):
            return False
        name = feature.get("feature", "")
        if not isinstance(name, str):
            return False
        name_lower = name.lower()
        if not (name_lower.startswith(("heating.", "ventilation.", "electricity."))
                and any(part in name_lower for part in (
                    "sensor", "temperature", "pressure", "compressor", "power",
                ))):
            return False
        if feature.get("isEnabled") is False or feature.get("isReady") is False:
            return False
        props = feature.get("properties")
        if not isinstance(props, dict) or not any(
            isinstance(value, dict) and value.get("value") is not None
            for value in props.values()
        ):
            return False
        timestamp = feature.get("timestamp")
        if not isinstance(timestamp, str) or not timestamp.strip():
            return False
        try:
            # Viessmann sends an ISO8601 timestamp, generally ending in Z.
            measured_at = datetime.fromisoformat(timestamp.strip().replace("Z", "+00:00"))
            if measured_at.tzinfo is None:
                return False
            age = now_epoch - measured_at.timestamp()
            return -300 <= age <= max_age_seconds
        except (ValueError, OverflowError, TypeError):
            return False

    def poll_and_publish(self):
        """Poll device status from Viessmann API and publish to MQTT."""
        if not self.vicare or not self.devices:
            return

        now = time.time()
        is_heartbeat = (now - self.last_heartbeat > self.heartbeat_interval)
        if is_heartbeat:
            self.last_heartbeat = now
            logger.info("Heartbeat triggered: republishing all values.")

        try:
            logger.debug("Polling data from Viessmann API...")
            self.quota.record_call()

            live_datapoints = {}
            ts_now = datetime.now().isoformat()

            include_device_topic = False
            mqtt_cfg = self.config.get("MQTT", {})
            if isinstance(mqtt_cfg, dict):
                idt_val = mqtt_cfg.get("include_device_topic", False)
                if isinstance(idt_val, str):
                    include_device_topic = idt_val.lower() in ["1", "true", "on", "yes"]
                else:
                    include_device_topic = bool(idt_val)

            def record(topic, val, unit="", desc="", writable=False, set_topic=None, allowed_values=None, command_name=None):
                if val is not None:
                    live_datapoints[topic] = {
                        "topic": topic,
                        "value": val,
                        "unit": unit,
                        "description": desc,
                        "writable": writable,
                        "set_topic": set_topic,
                        "allowed_values": allowed_values,
                        "command_name": command_name,
                        "timestamp": ts_now,
                    }
                    self.publish(topic, val, force=is_heartbeat)

            # Installation order may put an E3_TCU communication controller
            # before the real heating device. Select a stable primary device
            # for /device/* by type, without changing existing legacy topics.
            primary_device_idx = min(
                range(len(self.devices)),
                key=lambda idx: (self._primary_device_priority(self.devices[idx]), idx),
            )
            primary_device_online_published = False
            # Allow enough time for adaptive polling, but reject ancient cached
            # telemetry. No extra API request is made for this online check.
            telemetry_max_age = max(900, 3 * self.effective_poll_interval())
            for dev_idx, device in enumerate(self.devices):
                has_fresh_telemetry = False
                dev_type = getattr(device, "_device_type", "").lower()
                is_gateway = "gateway" in dev_type or "vitoconnect" in dev_type or type(device).__name__ == "Gateway"

                # Without numbered device topics, the legacy root namespace
                # belongs exclusively to the primary heating device. Otherwise
                # Zigbee/room controllers overwrite vitoconnect/model, /online,
                # /errors/count and similarly named readings on every poll.
                # To publish *all* devices independently, enable the existing
                # MQTT.include_device_topic setting instead.
                if not include_device_topic and not is_gateway and dev_idx != primary_device_idx:
                    logger.debug(
                        "Skipping non-primary device_%d (%s) in unnumbered MQTT mode",
                        dev_idx, getattr(device, "_device_model", type(device).__name__),
                    )
                    continue

                if include_device_topic:
                    dev_prefix = f"{self.base_topic}/device_{dev_idx}"
                    set_prefix = f"{self.base_topic}/set/device_{dev_idx}"
                else:
                    if is_gateway:
                        dev_prefix = f"{self.base_topic}/gateway"
                        set_prefix = f"{self.base_topic}/set/gateway"
                    else:
                        dev_prefix = f"{self.base_topic}"
                        set_prefix = f"{self.base_topic}/set"


                # Device General Info
                model = getattr(device, "_device_model", None)
                if not model:
                    model = self.safe_get(device, "getModel", getattr(device, "device_model", "Unknown"))
                
                # Do not publish online from stale _is_online here: the actual
                # sensor timestamps are only known after the raw feature scan.
                # Online topics are published at the end of this device's poll.
                serial = self.safe_get(device, "getSerial", "")

                record(f"{dev_prefix}/model", model, desc="Gerätemodell")
                if serial:
                    record(f"{dev_prefix}/serial", serial, desc="Seriennummer")

                # Core Temperatures & Sensors
                out_temp = self.safe_get(device, "getOutsideTemperature")
                if out_temp is not None:
                    record(f"{dev_prefix}/temperature/outside", round(out_temp, 2), "°C", "Außentemperatur")

                boiler_temp = self.safe_get(device, "getBoilerTemperature")
                if boiler_temp is not None:
                    record(f"{dev_prefix}/temperature/boiler", round(boiler_temp, 2), "°C", "Kesseltemperatur")

                supply_temp = self.safe_get(device, "getSupplyTemperature")
                if supply_temp is not None:
                    record(f"{dev_prefix}/temperature/supply", round(supply_temp, 2), "°C", "Vorlauftemperatur")

                return_temp = self.safe_get(device, "getReturnTemperature")
                if return_temp is not None:
                    record(f"{dev_prefix}/temperature/return", round(return_temp, 2), "°C", "Rücklauftemperatur")

                buffer_main_temp = self.safe_get(device, "getBufferMainTemperature")
                if buffer_main_temp is not None:
                    record(f"{dev_prefix}/temperature/buffer_main", round(buffer_main_temp, 2), "°C", "Pufferspeicher Temperatur (Mitte/Haupt)")

                buffer_top_temp = self.safe_get(device, "getBufferTopTemperature")
                if buffer_top_temp is not None:
                    record(f"{dev_prefix}/temperature/buffer_top", round(buffer_top_temp, 2), "°C", "Pufferspeicher Temperatur (Oben)")

                # Burner (Gas / Oil)
                burner_active = self.safe_get(device, "getBurnerActive")
                if burner_active is not None:
                    record(f"{dev_prefix}/burner/active", "1" if burner_active else "0", "", "Brenner aktiv")

                burner_hours = self.safe_get(device, "getBurnerHours")
                if burner_hours is not None:
                    record(f"{dev_prefix}/burner/hours", burner_hours, "h", "Brenner-Betriebsstunden")

                burner_starts = self.safe_get(device, "getBurnerStarts")
                if burner_starts is not None:
                    record(f"{dev_prefix}/burner/starts", burner_starts, "", "Brenner-Starts")

                burner_mod = self.safe_get(device, "getBurnerModulation")
                if burner_mod is not None:
                    record(f"{dev_prefix}/burner/modulation", burner_mod, "%", "Brennermodulation")

                # Burners collection (multi-stage or multi-burner)
                burners = getattr(device, "burners", [])
                for b_idx, b in enumerate(burners):
                    b_prefix = f"{dev_prefix}/burner_{b_idx}"
                    b_act = self.safe_get(b, "getActive")
                    if b_act is not None:
                        record(f"{b_prefix}/active", "1" if b_act else "0", "", f"Brenner {b_idx}: Aktiv")
                    b_hrs = self.safe_get(b, "getHours")
                    if b_hrs is not None:
                        record(f"{b_prefix}/hours", b_hrs, "h", f"Brenner {b_idx}: Betriebsstunden")
                    b_str = self.safe_get(b, "getStarts")
                    if b_str is not None:
                        record(f"{b_prefix}/starts", b_str, "", f"Brenner {b_idx}: Starts")
                    b_mod = self.safe_get(b, "getModulation")
                    if b_mod is not None:
                        record(f"{b_prefix}/modulation", b_mod, "%", f"Brenner {b_idx}: Modulation")

                # Heat pump / Compressors
                comp_active = self.safe_get(device, "getCompressorActive")
                if comp_active is not None:
                    record(f"{dev_prefix}/compressor/active", "1" if comp_active else "0", "", "Kompressor aktiv")

                comp_hours = self.safe_get(device, "getCompressorHours")
                if comp_hours is not None:
                    record(f"{dev_prefix}/compressor/hours", comp_hours, "h", "Kompressor-Betriebsstunden")

                comp_starts = self.safe_get(device, "getCompressorStarts")
                if comp_starts is not None:
                    record(f"{dev_prefix}/compressor/starts", comp_starts, "", "Kompressor-Starts")

                compressors = getattr(device, "compressors", [])
                for cp_idx, cp in enumerate(compressors):
                    cp_prefix = f"{dev_prefix}/compressor_{cp_idx}"
                    cp_act = self.safe_get(cp, "getActive")
                    if cp_act is not None:
                        record(f"{cp_prefix}/active", "1" if cp_act else "0", "", f"Kompressor {cp_idx}: Aktiv")
                    cp_hrs = self.safe_get(cp, "getHours")
                    if cp_hrs is not None:
                        record(f"{cp_prefix}/hours", cp_hrs, "h", f"Kompressor {cp_idx}: Betriebsstunden")
                    cp_str = self.safe_get(cp, "getStarts")
                    if cp_str is not None:
                        record(f"{cp_prefix}/starts", cp_str, "", f"Kompressor {cp_idx}: Starts")
                    cp_inlet = self.safe_get(cp, "getInletTemperature")
                    if cp_inlet is not None:
                        record(f"{cp_prefix}/temperature/inlet", round(cp_inlet, 2), "°C", f"Kompressor {cp_idx}: Eintrittstemperatur")
                    cp_outlet = self.safe_get(cp, "getOutletTemperature")
                    if cp_outlet is not None:
                        record(f"{cp_prefix}/temperature/outlet", round(cp_outlet, 2), "°C", f"Kompressor {cp_idx}: Austrittstemperatur")

                # Inverters / Condensors / Evaporators
                inverters = getattr(device, "inverters", [])
                for inv_idx, inv in enumerate(inverters):
                    inv_prefix = f"{dev_prefix}/inverter_{inv_idx}"
                    inv_pwr = self.safe_get(inv, "getPower")
                    if inv_pwr is not None:
                        record(f"{inv_prefix}/power", inv_pwr, "W", f"Inverter {inv_idx}: Leistung")
                    inv_cur = self.safe_get(inv, "getCurrent")
                    if inv_cur is not None:
                        record(f"{inv_prefix}/current", inv_cur, "A", f"Inverter {inv_idx}: Strom")
                    inv_temp = self.safe_get(inv, "getTemperature")
                    if inv_temp is not None:
                        record(f"{inv_prefix}/temperature", round(inv_temp, 2), "°C", f"Inverter {inv_idx}: Temperatur")

                # Domestic Hot Water (DHW)
                dhw_temp = self.safe_get(device, "getDomesticHotWaterStorageTemperature")
                if dhw_temp is not None:
                    record(f"{dev_prefix}/dhw/temperature", round(dhw_temp, 2), "°C", "Warmwassertemperatur (Speicher)")

                dhw_target = self.safe_get(device, "getDomesticHotWaterConfiguredTemperature")
                if dhw_target is None:
                    dhw_target = self.safe_get(device, "getDomesticHotWaterTargetTemperature")
                if dhw_target is None:
                    dhw_target = self.safe_get(device, "getDomesticHotWaterDesiredTemperature")
                if dhw_target is not None:
                    dhw_allowed = self.get_property_constraints(
                        device,
                        "heating.dhw.temperature.main",
                        cmd_name=("setTargetTemperature", "setTemperature"),
                        param_name=("temperature", "targetTemperature"),
                        default_range="10 - 65 °C",
                    )
                    record(
                        f"{dev_prefix}/dhw/target_temperature",
                        round(dhw_target, 2),
                        "°C",
                        "Warmwasser-Sollwert",
                        writable=True,
                        set_topic=f"{set_prefix}/dhw/target_temperature",
                        allowed_values=dhw_allowed,
                        command_name="setTargetTemperature",
                    )


                dhw_temp_top = self.safe_get(device, "getHotWaterStorageTemperatureTop")
                if dhw_temp_top is not None:
                    record(f"{dev_prefix}/dhw/temperature_top", round(dhw_temp_top, 2), "°C", "Warmwassertemperatur (Oben)")

                dhw_temp_mid = self.safe_get(device, "getDomesticHotWaterStorageTemperatureMiddle")
                if dhw_temp_mid is not None:
                    record(f"{dev_prefix}/dhw/temperature_middle", round(dhw_temp_mid, 2), "°C", "Warmwassertemperatur (Mitte)")

                dhw_temp_bot = self.safe_get(device, "getHotWaterStorageTemperatureBottom")
                if dhw_temp_bot is not None:
                    record(f"{dev_prefix}/dhw/temperature_bottom", round(dhw_temp_bot, 2), "°C", "Warmwassertemperatur (Unten)")

                dhw_outlet = self.safe_get(device, "getDomesticHotWaterOutletTemperature")
                if dhw_outlet is not None:
                    record(f"{dev_prefix}/dhw/outlet_temperature", round(dhw_outlet, 2), "°C", "Warmwasser Auslauftemperatur")

                dhw_pump = self.safe_get(device, "getDomesticHotWaterCirculationPump")
                if dhw_pump is None:
                    dhw_pump = self.safe_get(device, "getDomesticHotWaterCirculationPumpActive")
                if dhw_pump is not None:
                    record(f"{dev_prefix}/dhw/circulation_pump", "1" if dhw_pump else "0", "", "Warmwasser-Zirkulationspumpe")

                dhw_charge = self.safe_get(device, "getDomesticHotWaterOneTimeCharge")
                if dhw_charge is None:
                    dhw_charge = self.safe_get(device, "getOneTimeCharge")
                if dhw_charge is not None:
                    record(
                        f"{dev_prefix}/dhw/one_time_charge",
                        "1" if dhw_charge else "0",
                        "",
                        "Einmalige Warmwasserbereitung",
                        writable=True,
                        set_topic=f"{set_prefix}/dhw/one_time_charge",
                        allowed_values="start / on / 1, stop / off / 0",
                        command_name="activate / deactivate",
                    )

                dhw_charging = self.safe_get(device, "getDomesticHotWaterChargingActive")
                if dhw_charging is not None:
                    record(f"{dev_prefix}/dhw/charging_active", "1" if dhw_charging else "0", "", "Warmwasser-Ladung aktiv")

                # Solar System
                solar_col = self.safe_get(device, "getSolarCollectorTemperature")
                if solar_col is not None:
                    record(f"{dev_prefix}/solar/collector_temperature", round(solar_col, 2), "°C", "Solarkollektor Temperatur")

                solar_stg = self.safe_get(device, "getSolarStorageTemperature")
                if solar_stg is not None:
                    record(f"{dev_prefix}/solar/storage_temperature", round(solar_stg, 2), "°C", "Solarspeicher Temperatur")

                solar_pump = self.safe_get(device, "getSolarPumpActive")
                if solar_pump is not None:
                    record(f"{dev_prefix}/solar/pump_active", "1" if solar_pump else "0", "", "Solarpumpe aktiv")

                solar_pwr = self.safe_get(device, "getSolarPowerProductionToday")
                if solar_pwr is not None:
                    record(f"{dev_prefix}/solar/power_production_today", solar_pwr, "kWh", "Solar-Ertrag Heute")

                # Power & Energy Consumption Statistics
                power_today = self.safe_get(device, "getPowerConsumptionHeatingToday")
                if power_today is not None:
                    record(f"{dev_prefix}/power/heating_today", power_today, "kWh", "Stromverbrauch Heizung Heute")

                power_sum_day = self.safe_get(device, "getPowerSummaryConsumptionHeatingCurrentDay")
                if power_sum_day is not None:
                    record(f"{dev_prefix}/power/heating_current_day", power_sum_day, "kWh", "Stromverbrauch Heizung (aktueller Tag)")

                dhw_power_today = self.safe_get(device, "getPowerConsumptionDomesticHotWaterToday")
                if dhw_power_today is not None:
                    record(f"{dev_prefix}/power/dhw_today", dhw_power_today, "kWh", "Stromverbrauch Warmwasser Heute")

                # Supply Pressure (if supported)
                pressure = self.safe_get(device, "getSupplyPressure")
                if pressure is not None:
                    record(f"{dev_prefix}/pressure/supply", round(pressure, 2), "bar", "Anlagendruck / Vorlaufdruck")

                # Errors
                active_errors = self.safe_get(device, "getActiveErrors", [])
                error_count = len(active_errors) if active_errors else 0
                record(f"{dev_prefix}/errors/count", error_count, "", "Anzahl aktiver Fehler")
                if error_count > 0:
                    record(f"{dev_prefix}/errors/active", json.dumps(active_errors), "", "Aktive Fehlermeldungen")

                # Heating Circuits
                try:
                    circuits = getattr(device, "circuits", [])
                except PyViCareNotSupportedFeatureError:
                    circuits = []
                for c_idx, circuit in enumerate(circuits):
                    c_prefix = f"{dev_prefix}/circuit_{c_idx}"
                    c_set_prefix = f"{set_prefix}/circuit_{c_idx}"

                    mode = self.safe_get(circuit, "getActiveMode")
                    if mode is not None:
                        # Dynamically query supported modes from PyViCare/Viessmann API for this circuit
                        raw_modes = self.safe_get(circuit, "getModes")
                        modes_list = list(raw_modes) if (raw_modes and isinstance(raw_modes, (list, tuple, set))) else []

                        if mode and mode not in modes_list:
                            modes_list.append(mode)

                        if not modes_list:
                            modes_list = ["standby", "dhw", "dhwAndHeating", "dhwAndHeatingCooling", "heating", "cooling", "forcedReduced", "forcedNormal"]

                        allowed_modes_str = ", ".join(modes_list)

                        record(
                            f"{c_prefix}/mode",
                            mode,
                            "",
                            f"Heizkreis {c_idx}: Betriebsmodus",
                            writable=True,
                            set_topic=f"{c_set_prefix}/mode",
                            allowed_values=allowed_modes_str,
                            command_name="setMode",
                        )

                    program = self.safe_get(circuit, "getActiveProgram")
                    if program is not None:
                        record(f"{c_prefix}/program", program, "", f"Heizkreis {c_idx}: Aktives Programm")

                    target_t = self.safe_get(circuit, "getTargetTemperature")
                    if target_t is not None:
                        record(f"{c_prefix}/target_temperature", target_t, "°C", f"Heizkreis {c_idx}: Aktuelle Solltemperatur")

                    room_t = self.safe_get(circuit, "getRoomTemperature")
                    if room_t is not None:
                        record(f"{c_prefix}/room_temperature", round(room_t, 2), "°C", f"Heizkreis {c_idx}: Raumtemperatur")

                    c_id = getattr(circuit, "circuit", c_idx)
                    for prog_key, prog_label in (
                        ("normal", "Normal-Sollwert"),
                        ("comfort", "Komfort-Sollwert"),
                        ("reduced", "Absenk-Sollwert"),
                    ):
                        cap = prog_key.capitalize()
                        prog_temp = self.safe_get(circuit, f"get{cap}Temperature")
                        if prog_temp is None:
                            prog_temp = self.safe_get(circuit, f"get{cap}TargetTemperature")
                        if prog_temp is None and callable(getattr(circuit, "getDesiredTemperatureForProgram", None)):
                            prog_temp = self.safe_get(lambda c=circuit, p=prog_key: c.getDesiredTemperatureForProgram(p))
                        if prog_temp is not None:
                            prog_allowed = self.get_property_constraints(
                                circuit,
                                f"heating.circuits.{c_id}.operating.programs.{prog_key}",
                                cmd_name=("setTemperature", "setTargetTemperature"),
                                param_name=("targetTemperature", "temperature"),
                                default_range="10 - 30 °C",
                            )
                            record(
                                f"{c_prefix}/{prog_key}_temperature",
                                prog_temp,
                                "°C",
                                f"Heizkreis {c_idx}: {prog_label}",
                                writable=True,
                                set_topic=f"{c_set_prefix}/{prog_key}_temperature",
                                allowed_values=prog_allowed,
                                command_name=f"set{cap}Temperature",
                            )


                    slope = self.safe_get(circuit, "getHeatingCurveSlope")
                    if slope is not None:
                        record(f"{c_prefix}/heating_curve_slope", slope, "", f"Heizkreis {c_idx}: Heizkennlinie Neigung")

                    shift = self.safe_get(circuit, "getHeatingCurveShift")
                    if shift is not None:
                        record(f"{c_prefix}/heating_curve_shift", shift, "K", f"Heizkreis {c_idx}: Heizkennlinie Niveau")

                    c_supply = self.safe_get(circuit, "getSupplyTemperature")
                    if c_supply is not None:
                        record(f"{c_prefix}/supply_temperature", round(c_supply, 2), "°C", f"Heizkreis {c_idx}: Vorlauftemperatur")

                    c_pump = self.safe_get(circuit, "getCirculationPumpActive")
                    if c_pump is not None:
                        record(f"{c_prefix}/pump_active", "1" if c_pump else "0", "", f"Heizkreis {c_idx}: Umwälzpumpe aktiv")

                    c_frost = self.safe_get(circuit, "getFrostProtectionActive")
                    if c_frost is not None:
                        record(f"{c_prefix}/frost_protection_active", "1" if c_frost else "0", "", f"Heizkreis {c_idx}: Frostschutz aktiv")

                # Dynamic Raw Feature Scanner:
                # Viessmann provides many more granular features in the cached features list.
                # We inspect all features and extract any values (numbers, booleans, strings) so all datapoints are available.
                raw_cfg = getattr(device, "_raw_config", None)
                if raw_cfg and hasattr(raw_cfg, "get_raw_json"):
                    try:
                        raw_data = raw_cfg.get_raw_json()
                        feature_list = raw_data.get("data", []) if isinstance(raw_data, dict) else []
                        for f_item in feature_list:
                            if not isinstance(f_item, dict):
                                continue
                            if not has_fresh_telemetry and self._has_fresh_device_telemetry(
                                f_item, now, telemetry_max_age
                            ):
                                has_fresh_telemetry = True
                            f_name = f_item.get("feature", "")
                            if not f_name:
                                continue
                            f_props = f_item.get("properties", {})
                            if not isinstance(f_props, dict):
                                continue
                            
                            # Check for writable commands and extract constraints/allowed values
                            commands = f_item.get("commands", {})
                            if self._is_validated_schedule_feature(f_name) and isinstance(commands, dict):
                                command_spec = commands.get("setSchedule", {})
                                params = command_spec.get("params") if isinstance(command_spec, dict) else {}
                                if not isinstance(params, dict):
                                    params = {}
                                schedule_spec = params.get("newSchedule", {})
                                meta = schedule_spec.get("constraints", {}) if isinstance(schedule_spec, dict) else {}
                                if isinstance(meta, dict):
                                    # Reuse metadata from the existing feature poll. No extra API call.
                                    self._schedule_constraints[f_name] = meta.copy()
                            is_writable = False
                            allowed_val_info = None
                            cmd_name = None

                            # Exclude device internal telemetry/serial/metadata from writable command discovery
                            ignore_writable = f_name.startswith("device.") or "serial" in f_name or "identification" in f_name or "message" in f_name

                            if isinstance(commands, dict) and commands and not ignore_writable:
                                for c_name, c_obj in commands.items():
                                    if isinstance(c_obj, dict):
                                        if c_obj.get("isExecutable", True) is False:
                                            continue
                                        is_writable = True
                                        cmd_name = c_name
                                        params = c_obj.get("params", {}) if isinstance(c_obj, dict) else {}
                                        for param_key, param_spec in params.items():
                                            if isinstance(param_spec, dict):
                                                constraints = param_spec.get("constraints", {})
                                                if isinstance(constraints, dict):
                                                    if "enum" in constraints:
                                                        allowed_val_info = ", ".join(str(e) for e in constraints["enum"])
                                                    elif "min" in constraints and "max" in constraints:
                                                        step_str = f" (Schritt {constraints.get('stepping')})" if "stepping" in constraints else ""
                                                        unit_str = f" {constraints.get('unit')}" if "unit" in constraints else ""
                                                        allowed_val_info = f"{constraints['min']} - {constraints['max']}{unit_str}{step_str}"
                                        if allowed_val_info:
                                            break
                            
                            for p_key, p_val in f_props.items():
                                if not isinstance(p_val, dict):
                                    continue
                                val = p_val.get("value")
                                unit = p_val.get("unit", "")
                                p_type = p_val.get("type", "")

                                # Handle lists/arrays (e.g. error lists, schedule lists, daily values)
                                if isinstance(val, list):
                                    if len(val) == 1 and isinstance(val[0], (int, float, str, bool)):
                                        val = val[0]
                                    else:
                                        val = json.dumps(val)
                                elif isinstance(val, dict):
                                    val = json.dumps(val)

                                if val is not None:
                                    # Normalize boolean representation
                                    if isinstance(val, bool):
                                        val = "1" if val else "0"

                                    feat_slug = f_name.replace(".", "/")
                                    prop_slug = p_key.replace(".", "/")
                                    f_topic = f"{dev_prefix}/features/{feat_slug}/{prop_slug}"
                                    f_set = f"{set_prefix}/features/{feat_slug}" if is_writable else None
                                    prop_writable = is_writable
                                    prop_command = cmd_name
                                    prop_allowed = allowed_val_info

                                    # A feature can have several properties but different
                                    # API actions per property. For DHW hysteresis, do not
                                    # mark switchOffValue writable just because e.g.
                                    # setHysteresisSwitchOnValue is executable.
                                    if f_name == "heating.dhw.temperature.hysteresis":
                                        hysteresis_actions = {
                                            "value": "setHysteresis",
                                            "switchOnValue": "setHysteresisSwitchOnValue",
                                            "switchOffValue": "setHysteresisSwitchOffValue",
                                        }
                                        desired_command = hysteresis_actions.get(p_key)
                                        command_meta = (commands.get(desired_command)
                                                        if isinstance(commands, dict) and desired_command else None)
                                        prop_writable = (
                                            isinstance(command_meta, dict)
                                            and command_meta.get("isExecutable") is True
                                        )
                                        prop_command = desired_command if prop_writable else None
                                        f_set = (
                                            f"{set_prefix}/features/{feat_slug}/{desired_command}"
                                            if prop_writable else None
                                        )
                                        prop_allowed = None
                                        if prop_writable:
                                            constraints = (
                                                command_meta.get("params", {})
                                                .get("hysteresis", {})
                                                .get("constraints", {})
                                            )
                                            if isinstance(constraints, dict):
                                                if "min" in constraints and "max" in constraints:
                                                    step = constraints.get("stepping")
                                                    step_str = f" (Schritt {step})" if step is not None else ""
                                                    unit_str = f" {constraints.get('unit', 'K')}"
                                                    prop_allowed = (
                                                        f"{constraints['min']} - {constraints['max']}"
                                                        f"{unit_str}{step_str}"
                                                    )

                                    # Record with the appropriate command for this property
                                    desc_label = f"{f_name}.{p_key}"
                                    record(
                                        f_topic,
                                        val,
                                        unit=unit,
                                        desc=desc_label,
                                        writable=prop_writable,
                                        set_topic=f_set,
                                        allowed_values=prop_allowed,
                                        command_name=prop_command,
                                    )

                    except Exception as ex:
                        logger.debug(f"Dynamic feature scanning skipped for {dev_prefix}: {ex}")

                # Device status from the initial installations response is a
                # snapshot, and may be false even with current sensor telemetry.
                # Keep the API-reported state visible for diagnostics.
                raw_cfg = getattr(device, "_raw_config", device)
                api_raw_status = getattr(raw_cfg, "status", None)
                api_online = self._normalize_device_online_status(api_raw_status)
                if api_online is None:
                    api_online = getattr(device, "_is_online", None)
                # Positive evidence from fresh sensor timestamps can compensate
                # for Viessmann's documented incorrect Offline metadata.
                # An API call succeeding by itself is NOT proof of device online.
                if is_gateway:
                    effective_online = api_online is True
                    online_source = "viessmann_status" if api_online is not None else "unknown"
                else:
                    effective_online = (api_online is True) or has_fresh_telemetry
                    online_source = (
                        "fresh_telemetry" if has_fresh_telemetry and api_online is not True
                        else "viessmann_status" if api_online is not None else "unknown"
                    )
                record(f"{dev_prefix}/online", "1" if effective_online else "0",
                       desc="Online Status (API oder aktuelle Gerätetelemetrie)")

                if dev_idx == primary_device_idx and not is_gateway:
                    # Stable generic alias for the preferred physical device,
                    # including numbered multi-device mode. Do not select an
                    # E3_TCU just because it happened to appear first.
                    alias = f"{self.base_topic}/device"
                    record(f"{alias}/online", "1" if effective_online else "0",
                           desc="Hauptgerät: Online (API oder aktuelle Telemetrie)")
                    record(f"{alias}/model", model,
                           desc="Hauptgerät: ausgewähltes Gerätemodell")
                    record(f"{alias}/api_status",
                           str(api_raw_status) if api_raw_status is not None else "unknown",
                           desc="Hauptgerät: ursprünglicher API-Gerätestatus")
                    record(f"{alias}/online_source", online_source,
                           desc="Hauptgerät: Quelle für Online-Erkennung")
                    primary_device_online_published = True
                    diagnosis = (str(model), api_raw_status, effective_online, online_source)
                    if self._device_online_diagnostics.get(alias) != diagnosis:
                        self._device_online_diagnostics[alias] = diagnosis
                        if api_online is False and has_fresh_telemetry:
                            logger.warning(
                                "Viessmann reports %s as offline, but recent device telemetry "
                                "is available; device/online=1 (source=fresh_telemetry)", model,
                            )
                        else:
                            logger.info(
                                "Primary device %s: API status=%r, online=%s, source=%s",
                                model, api_raw_status, int(effective_online), online_source,
                            )

            if not primary_device_online_published:
                logger.warning(
                    "No primary non-gateway device available for %s/device/online",
                    self.base_topic,
                )

            # Show local polling configuration beside the API-quota counters
            # in Status & Live Data. The setting still uses Cron.interval;
            # config/* MQTT aliases remain available for existing clients.
            record(
                f"{self.base_topic}/quota/poll_interval",
                self.poll_interval,
                "s",
                "Abfrage-Intervall",
                writable=True,
                set_topic=f"{self.base_topic}/set/quota/poll_interval",
                allowed_values=", ".join(str(n) for n in
                    sorted(self._poll_interval_web_choices(
                        self.config.get("Cron", {}).get("interval", "120")))) + " s",
                command_name="Abfrage-Intervall setzen",
            )
            # Quota info
            calls_24h = self.quota.count_24h()
            rem_24h = self.quota.remaining_24h()
            record(f"{self.base_topic}/quota/calls_24h", calls_24h, "", "API-Aufrufe (24h)")
            record(f"{self.base_topic}/quota/remaining", rem_24h, "", "Verbleibende API-Aufrufe")
            record(f"{self.base_topic}/last_poll", ts_now, "", "Letzter Abfrage-Zeitstempel")

            # Save live values file to RAM for Web-UI
            try:
                values_file = Path("/run/shm") / f"{PLUGIN_NAME}_values.json"
                if not values_file.parent.exists():
                    values_file = Path("/tmp") / f"{PLUGIN_NAME}_values.json"
                with open(values_file, "w", encoding="utf-8") as vf:
                    json.dump(live_datapoints, vf, indent=2)
            except Exception as e:
                logger.debug(f"Could not write live values file: {e}")

            self.consecutive_invalid_data = 0

            # Write stats to RAM file for Web-UI
            self.update_stats_file()

        except PyViCareRateLimitError:
            logger.warning("Viessmann rate limit hit! Cooldown for 120s.")
            self.rate_limit_until = time.time() + 120
        except PyViCareInvalidDataError as e:
            self.consecutive_invalid_data += 1
            logger.warning(
                f"Viessmann API returned invalid/missing data ({self.consecutive_invalid_data}/5): {e}. Cooldown for 60s."
            )
            self.rate_limit_until = time.time() + 60
            if self.consecutive_invalid_data >= 5:
                logger.warning("Repeated invalid/missing data from Viessmann API. Resetting OAuth session/token for fresh re-authentication...")
                if TOKEN_FILE.exists():
                    try:
                        TOKEN_FILE.unlink()
                    except Exception:
                        pass
                self.vicare = None
                self.devices = []
                self.consecutive_invalid_data = 0
        except Exception as e:
            err_str = str(e)
            if "500" in err_str or "timeout" in err_str.lower():
                logger.warning(f"Viessmann API server error/timeout: {e}. Cooldown for 60s.")
                self.rate_limit_until = time.time() + 60
            else:
                logger.error(f"Error polling Viessmann API: {e}", exc_info=True)

    def update_stats_file(self):
        try:
            stats = {
                "timestamp": datetime.now().isoformat(),
                "calls_24h": self.quota.count_24h(),
                "remaining_24h": self.quota.remaining_24h(),
                "devices_count": len(self.devices),
                "is_running": True,
            }
            with open(STATS_FILE, "w") as f:
                json.dump(stats, f)
        except Exception:
            pass

    def run(self):
        """Main daemon loop."""
        self.running = True
        logger.info("Vitoconnect daemon started.")

        # Write PID file (skip if daemon.sh already wrote current PID)
        try:
            already_written = PID_FILE.exists() and PID_FILE.read_text().strip() == str(os.getpid())
            if not already_written:
                PID_FILE.write_text(str(os.getpid()))
        except PermissionError as e:
            logger.warning(f"Could not write PID file ({e}). Run 'chown loxberry:loxberry {PID_FILE}' as root to fix.")
        except Exception as e:
            logger.warning(f"Could not write PID file: {e}")

        # Set up signal handling
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)

        if not self.load_config():
            logger.warning(f"Configuration not found or empty at {self.config_path}. Waiting for user configuration...")
        else:
            logger.info(f"Polling interval set to {self.poll_interval}s")
            self.init_mqtt()
            if not self.init_vicare():
                logger.warning("Initial Viessmann authentication failed. Will retry in main loop.")

        # Start independently of authentication and successful API polling.
        self.start_daemon_heartbeat()
        self.update_stats_file()
        last_poll_time = 0
        last_config_check = 0
        last_auth_attempt = 0
        last_mqtt_check = 0
        auth_backoff = 300  # wait 5 min after auth failure before retrying Viessmann
        self._last_cfg_mtime_ns = self.config_path.stat().st_mtime_ns if self.config_path.exists() else 0

        while self.running:
            # MQTT messages arrive in paho's network thread. The actual restart
            # belongs to the main thread to avoid interrupting its own callback.
            if self._mqtt_restart_requested.is_set():
                break
            now = time.time()

            # MQTT Watchdog: verify connection every 15s and reconnect if down
            if now - last_mqtt_check >= 15:
                last_mqtt_check = now
                if self.get_mqtt_settings():
                    mqtt_alive = False
                    if self.mqtt_client:
                        try:
                            mqtt_alive = self.mqtt_client.is_connected()
                        except Exception:
                            mqtt_alive = False
                    if not mqtt_alive:
                        logger.warning("MQTT watchdog detected disconnected or dead client. Reconnecting...")
                        try:
                            self.init_mqtt()
                        except Exception as ex:
                            logger.error(f"Error during MQTT reconnection: {ex}")

            # Check if config file or LoxBerry loglevel changed
            if now - last_config_check >= 5:
                last_config_check = now
                self.update_loglevel()
                if self.config_path.exists():
                    try:
                        curr_mtime_ns = self.config_path.stat().st_mtime_ns
                        if curr_mtime_ns != self._last_cfg_mtime_ns:
                            self._last_cfg_mtime_ns = curr_mtime_ns
                            logger.info("Configuration change detected on disk. Reloading...")
                            self.load_config()
                            # Reset auth backoff on new config
                            last_auth_attempt = 0
                            if not self.mqtt_client or not self.mqtt_client.is_connected():
                                self.init_mqtt()
                            self.init_vicare()
                    except Exception as e:
                        logger.warning(f"Error checking config file modification: {e}")


            # If credentials are not yet available, wait
            has_creds = bool(self.config and self.config.get("user") and self.config.get("apikey"))
            if not has_creds:
                time.sleep(1)
                continue

            # Viessmann authentication retry with backoff if not connected
            if not self.vicare or not self.devices:
                if now - last_auth_attempt >= auth_backoff:
                    last_auth_attempt = now
                    logger.info("Retrying Viessmann API authentication...")
                    self.init_vicare()
                else:
                    time.sleep(1)
                    continue

            if not self.devices:
                time.sleep(1)
                continue

            # Check if API cooldown is active (after rate limit or server error)
            if getattr(self, "rate_limit_until", 0) > now:
                time.sleep(1)
                continue

            # Dynamic interval if quota is running low
            actual_interval = self.effective_poll_interval()
            self.publish_poll_interval_status()
            if self.force_poll or (now - last_poll_time >= actual_interval):
                self.force_poll = False
                last_poll_time = now
                self.poll_and_publish()

            time.sleep(1)

        restarting = self._mqtt_restart_requested.is_set() and self.running
        if restarting:
            logger.info("Vitoconnect daemon restarting via MQTT command.")
        else:
            logger.info("Vitoconnect daemon terminating.")
        self.stop_daemon_heartbeat()
        self.quota.save(force=True)
        if self.mqtt_client:
            # Graceful shutdown: publish offline before stopping the MQTT loop.
            # Unexpected disconnects are handled by the broker's Last Will.
            self._publish_daemon_status(self.mqtt_client, "offline", wait=True)
            self.mqtt_client.disconnect()
            self.mqtt_client.loop_stop()

        if restarting:
            # execv() replaces the current process with a fresh Python daemon.
            # PID and parent/supervisor are preserved, unlike spawning a second
            # daemon from the MQTT callback or killing a random PID.
            os.environ["VITOCONNECT_LAST_MQTT_RESTART_AT"] = str(time.time())
            os.environ["VITOCONNECT_MQTT_RESTART_PENDING"] = "1"
            argv = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
            logger.info("Re-executing Vitoconnect daemon: %s", argv[:2])
            try:
                os.execv(sys.executable, argv)
            except OSError as exc:
                logger.critical("MQTT-triggered daemon restart failed: %s", exc)
                # On failure, return a failure code so an external supervisor
                # can distinguish it from a clean shutdown.
                return 1

        if PID_FILE.exists():
            try:
                PID_FILE.unlink()
            except Exception:
                pass
        return 0

    def stop(self, *args):
        logger.info("Received termination signal.")
        # External stop/termination always overrides a pending MQTT restart.
        self.running = False
        self._mqtt_restart_requested.clear()


def main():
    daemon = VitoconnectDaemon(CONFIG_FILE)
    return daemon.run()


if __name__ == "__main__":
    sys.exit(main())
