"""Constants for the FranklinWH integration."""
from typing import Final

DOMAIN: Final = "franklin_wh"

# Configuration
CONF_GATEWAY_ID: Final = "gateway_id"

# Default values
DEFAULT_NAME: Final = "FranklinWH"
DEFAULT_SCAN_INTERVAL: Final = 60  # seconds
# Direct Connect is polled this often; the cloud keeps DEFAULT_SCAN_INTERVAL.
LOCAL_SCAN_INTERVAL: Final = 10  # seconds

# Options
CONF_SCAN_INTERVAL: Final = "scan_interval"
CONF_CONNECTION: Final = "connection"
CONF_HOST: Final = "host"
CONF_MODBUS: Final = "modbus"
CONNECTION_CLOUD: Final = "cloud"
CONNECTION_LOCAL: Final = "local"

# Where the latest live readings came from
SOURCE_CLOUD: Final = "cloud"
SOURCE_DIRECT_CONNECT: Final = "direct_connect"
SOURCE_MODBUS: Final = "modbus"

# Device info
MANUFACTURER: Final = "FranklinWH"
MODEL: Final = "aPower/aGate Energy Storage System"

# Attributes
ATTR_GATEWAY_ID: Final = "gateway_id"
ATTR_BATTERY_SOC: Final = "battery_soc"
ATTR_BATTERY_USE: Final = "battery_use"
ATTR_HOME_LOAD: Final = "home_load"
ATTR_GRID_USE: Final = "grid_use"
ATTR_SOLAR_PRODUCTION: Final = "solar_production"
ATTR_GENERATOR_PRODUCTION: Final = "generator_production"

# Services
SERVICE_SET_OPERATION_MODE: Final = "set_operation_mode"
SERVICE_SET_BATTERY_RESERVE: Final = "set_battery_reserve"
SERVICE_SET_MODE_RESERVE: Final = "set_mode_reserve"

# Operation modes
MODE_SELF_USE: Final = "self_use"
MODE_BACKUP: Final = "backup"
MODE_TIME_OF_USE: Final = "time_of_use"
MODE_CLEAN_BACKUP: Final = "clean_backup"

OPERATION_MODES: Final = [
    MODE_SELF_USE,
    MODE_BACKUP,
    MODE_TIME_OF_USE,
    MODE_CLEAN_BACKUP,
]
