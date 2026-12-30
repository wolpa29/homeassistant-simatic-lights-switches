# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Constants for the PLC Control for S7 integration."""

DOMAIN = "simatic"

# Config entry
CONF_RACK = "rack"
CONF_SLOT = "slot"
CONF_LIB = "lib"  # Obsolete but accepted in existing entries.
CONF_WRITE_MODE = "write_mode"

# Config subentries
CONF_DB_NUMBER = "db_number"
CONF_START_OFFSET = "start_offset"
CONF_BIT_OFFSET = "bit_offset"
CONF_PULSE_MS = "pulse_ms"
CONF_MODE = "mode"
CONF_OFF_CONTROL = "off_control"
CONF_INVERT_FEEDBACK = "invert_feedback"
CONF_CONFIRM_TIMEOUT = "confirm_timeout"
DEFAULT_CONFIRM_TIMEOUT = 2.5

CONF_SENSOR_AREA = "sensor_area"
CONF_SENSOR_DB_NUMBER = "sensor_db_number"
CONF_SENSOR_START_OFFSET = "sensor_start_offset"
CONF_SENSOR_BIT_OFFSET = "sensor_bit_offset"

CONF_UP_ID = "up_id"
CONF_DOWN_ID = "down_id"

SUBENTRY_TYPE_LIGHT = "light"
SUBENTRY_TYPE_SWITCH = "switch"
SUBENTRY_TYPE_BUTTON = "button"
SUBENTRY_TYPE_COVER = "cover"

# A local observation build can lock all entries without touching HA storage.
# This flag applies to actions issued by this integration only.
FORCE_READ_ONLY = False
