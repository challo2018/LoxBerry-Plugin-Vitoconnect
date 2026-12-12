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
import signal
import logging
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
        self.heartbeat_interval = 1800  # 30 min
        self.current_loglevel = None
        self.rate_limit_until = 0
        self.consecutive_invalid_data = 0

    def apply_poll_interval(self):
        """Parse Cron.interval from self.config and apply clamped poll_interval (>= 60s)."""
        interval_raw = self.config.get("Cron", {}).get("interval", "120")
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
                is_online = getattr(d, "status", "") == "Online" if hasattr(d, "status") else True
                if hasattr(d, "asAutoDetectDevice"):
                    try:
                        typed_dev = d.asAutoDetectDevice()
                        # Attach metadata for easy access in poll loop
                        setattr(typed_dev, "_device_model", dev_model)
                        setattr(typed_dev, "_device_type", dev_type)
                        setattr(typed_dev, "_is_online", is_online)
                        setattr(typed_dev, "_raw_config", d)
                        self.devices.append(typed_dev)
                        logger.info(f"Initialized device: {dev_model} ({dev_type}) -> {type(typed_dev).__name__}")
                    except Exception as ex:
                        logger.warning(f"Could not auto-detect typed device for {dev_model}: {ex}. Using raw device.")
                        self.devices.append(d)
                else:
                    self.devices.append(d)

            logger.info(f"Connected to Viessmann API. Found {len(self.devices)} device(s).")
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

        # Stop and cleanly disconnect any existing MQTT client before reconnecting
        if self.mqtt_client:
            try:
                self.mqtt_client.loop_stop()
                self.mqtt_client.disconnect()
            except Exception:
                pass
            self.mqtt_client = None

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
            logger.info(f"Subscribed to command topics: {set_topic}")
            self.publish(f"{self.base_topic}/status", "online", retain=True, force=True)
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

    def handle_command(self, subtopic: str, value: str):
        """Execute command via PyViCare with full error shielding."""
        try:
            if not self.devices:
                logger.warning("No active device to handle command.")
                return

            if getattr(self, "rate_limit_until", 0) > time.time():
                remaining = int(self.rate_limit_until - time.time())
                logger.warning(f"Viessmann API rate limit cooldown active ({remaining}s remaining). Command '{subtopic}' rejected.")
                return

            parts = [p for p in subtopic.strip("/").split("/") if p]
            if not parts:
                return

            # Check if a specific device is targeted: e.g. device_0/... or device/0/...
            target_device = None
            if parts[0].startswith("device_"):
                try:
                    dev_idx = int(parts[0].split("_")[1])
                    if dev_idx < len(self.devices):
                        target_device = self.devices[dev_idx]
                    parts = parts[1:]
                except (ValueError, IndexError):
                    pass
            elif parts[0] == "device" and len(parts) > 1 and parts[1].isdigit():
                dev_idx = int(parts[1])
                if dev_idx < len(self.devices):
                    target_device = self.devices[dev_idx]
                parts = parts[2:]

            # If no specific device is targeted, find the first heating/active device safely
            if not target_device:
                target_device = self.devices[0]
                for d in self.devices:
                    circs = self.safe_prop(d, "circuits", None)
                    if (
                        circs
                        or hasattr(d, "setDomesticHotWaterTemperature")
                        or hasattr(d, "activateOneTimeCharge")
                        or hasattr(d, "setDomesticHotWaterTargetTemperature")
                    ):
                        target_device = d
                        break

            device = target_device
            sub = "/".join(parts)
            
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
                        temp = float(value)
                        logger.info(f"Setting Circuit {circuit_idx} normal temperature to {temp}°C")
                        self._set_circuit_program_temperature(device, circuit, circuit_idx, "normal", temp)
                    elif cmd in ["comfort_temperature", "comfort"]:
                        temp = float(value)
                        logger.info(f"Setting Circuit {circuit_idx} comfort temperature to {temp}°C")
                        self._set_circuit_program_temperature(device, circuit, circuit_idx, "comfort", temp)
                    elif cmd in ["reduced_temperature", "reduced"]:
                        temp = float(value)
                        logger.info(f"Setting Circuit {circuit_idx} reduced temperature to {temp}°C")
                        self._set_circuit_program_temperature(device, circuit, circuit_idx, "reduced", temp)
                    elif cmd in ["mode", "operating_mode"]:
                        logger.info(f"Setting Circuit {circuit_idx} mode to {value}")
                        circuit.setMode(value)
                    self.quota.record_call()
                    self.force_poll = True
                    return

            # DHW Commands (simple topics like dhw/target_temperature or dhw/temperature or dhw/one_time_charge)
            if not sub.startswith("features/") and "dhw" in sub and ("target_temperature" in sub or "temperature" in sub or "one_time_charge" in sub):
                raw_cfg = getattr(device, "_raw_config", None)
                if "target_temperature" in sub or "temperature" in sub:
                    temp = float(value)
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
                elif "one_time_charge" in sub:
                    if value.lower() in ["1", "start", "true", "on"]:
                        logger.info("Activating DHW one-time charge")
                        if hasattr(device, "activateOneTimeCharge"):
                            device.activateOneTimeCharge()
                        elif hasattr(device, "activateDomesticHotWaterOneTimeCharge"):
                            device.activateDomesticHotWaterOneTimeCharge()
                        elif raw_cfg and hasattr(raw_cfg, "service"):
                            raw_cfg.service.setProperty(raw_cfg.accessor, "heating.dhw.oneTimeCharge", "activate", {})
                        else:
                            raise AttributeError(f"'{type(device).__name__}' object has no attribute 'activateOneTimeCharge'")
                    else:
                        logger.info("Deactivating DHW one-time charge")
                        if hasattr(device, "deactivateOneTimeCharge"):
                            device.deactivateOneTimeCharge()
                        elif hasattr(device, "deactivateDomesticHotWaterOneTimeCharge"):
                            device.deactivateDomesticHotWaterOneTimeCharge()
                        elif raw_cfg and hasattr(raw_cfg, "service"):
                            raw_cfg.service.setProperty(raw_cfg.accessor, "heating.dhw.oneTimeCharge", "deactivate", {})
                        else:
                            raise AttributeError(f"'{type(device).__name__}' object has no attribute 'deactivateOneTimeCharge'")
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

                # Infer action if not specified
                if not action:
                    if "schedule" in feat_name:
                        action = "setSchedule"
                    elif "operating.programs." in feat_name:
                        action = "setTemperature"
                    elif "temperature" in feat_name or feat_name.endswith(".main") or feat_name.endswith(".top"):
                        action = "setTargetTemperature"
                    elif "mode" in feat_name:
                        action = "setMode"
                    else:
                        action = "setMode"

                # Infer payload structure for Viessmann API commands
                if action == "setSchedule":
                    if isinstance(payload_val, dict) and "newSchedule" not in payload_val:
                        payload_val = {"newSchedule": payload_val}
                elif action == "setTemperature":
                    if not isinstance(payload_val, dict):
                        try:
                            payload_val = {"targetTemperature": float(payload_val)}
                        except ValueError:
                            payload_val = {"targetTemperature": payload_val}
                elif action == "setTargetTemperature":
                    if not isinstance(payload_val, dict):
                        try:
                            payload_val = {"temperature": float(payload_val)}
                        except ValueError:
                            payload_val = {"temperature": payload_val}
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
                    self.quota.record_call()
                    self.force_poll = True
                    return

            logger.warning(f"Unrecognized command subtopic: {subtopic}")
        except PyViCareRateLimitError:
            logger.warning(f"Viessmann API rate limit hit while executing '{subtopic}'! Entering 120s cooldown.")
            self.rate_limit_until = time.time() + 120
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

            for dev_idx, device in enumerate(self.devices):
                dev_type = getattr(device, "_device_type", "").lower()
                is_gateway = "gateway" in dev_type or "vitoconnect" in dev_type or type(device).__name__ == "Gateway"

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
                
                is_online = getattr(device, "_is_online", None)
                if is_online is None:
                    is_online = self.safe_get(device, "isOnline", True)
                
                serial = self.safe_get(device, "getSerial", "")

                record(f"{dev_prefix}/model", model, desc="Gerätemodell")
                record(f"{dev_prefix}/online", "1" if is_online else "0", desc="Online Status")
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
                circuits = getattr(device, "circuits", [])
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
                            f_name = f_item.get("feature", "")
                            if not f_name:
                                continue
                            f_props = f_item.get("properties", {})
                            if not isinstance(f_props, dict):
                                continue
                            
                            # Check for writable commands and extract constraints/allowed values
                            commands = f_item.get("commands", {})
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
                                    
                                    # Record with feature name as description and command constraints
                                    desc_label = f"{f_name}.{p_key}"
                                    record(
                                        f_topic,
                                        val,
                                        unit=unit,
                                        desc=desc_label,
                                        writable=is_writable,
                                        set_topic=f_set,
                                        allowed_values=allowed_val_info,
                                        command_name=cmd_name,
                                    )

                    except Exception as ex:
                        logger.debug(f"Dynamic feature scanning skipped for {dev_prefix}: {ex}")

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

        self.update_stats_file()
        last_poll_time = 0
        last_config_check = 0
        last_auth_attempt = 0
        last_mqtt_check = 0
        auth_backoff = 300  # wait 5 min after auth failure before retrying Viessmann
        last_cfg_mtime = self.config_path.stat().st_mtime if self.config_path.exists() else 0

        while self.running:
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
                        curr_mtime = self.config_path.stat().st_mtime
                        if curr_mtime != last_cfg_mtime:
                            last_cfg_mtime = curr_mtime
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
            actual_interval = self.poll_interval
            if self.quota.is_quota_critical():
                actual_interval = max(300, self.poll_interval * 2)
                logger.warning(f"Quota is low! Throttling poll interval to {actual_interval}s")

            if self.force_poll or (now - last_poll_time >= actual_interval):
                self.force_poll = False
                last_poll_time = now
                self.poll_and_publish()

            time.sleep(1)

        logger.info("Vitoconnect daemon terminating.")
        self.quota.save(force=True)
        if self.mqtt_client:
            self.publish(f"{self.base_topic}/status", "offline", retain=True, force=True)
            self.mqtt_client.loop_stop()
            self.mqtt_client.disconnect()

        if PID_FILE.exists():
            try:
                PID_FILE.unlink()
            except Exception:
                pass
        return 0

    def stop(self, *args):
        logger.info("Received termination signal.")
        self.running = False


def main():
    daemon = VitoconnectDaemon(CONFIG_FILE)
    return daemon.run()


if __name__ == "__main__":
    sys.exit(main())
