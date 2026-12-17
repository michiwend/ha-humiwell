"""Constants for the Humiwell integration."""

DOMAIN = "humiwell"
MANUFACTURER = "Philips"

CONF_AUTH = "auth"            # AirPlusCloud state: msecret, user_id, jwt
CONF_DEVICE_ID = "device_id"
CONF_MODEL = "model"
CONF_SIGNING_VALUE = "signing_value"
CONF_CODE = "code"

CONNECT_TIMEOUT = 30          # s for the first connection at setup
RECONNECT_INTERVAL = 60       # s between connection checks / reconnect attempts
