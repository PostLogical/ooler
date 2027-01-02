"""Constants for the Ooler Sleep System integration."""

import logging

DOMAIN = "ooler"

CONF_MODEL = "model"

_LOGGER = logging.getLogger(__package__)

DEFAULT_MIN_TEMP_F = 54
DEFAULT_MAX_TEMP_F = 116
DEFAULT_MIN_TEMP_C = 12
DEFAULT_MAX_TEMP_C = 47

# The two settings either side of the range, which the device shows as LO and HI.
TEMP_LO_F = 45
TEMP_HI_F = 120
