"""Constants for the TocToc intercom integration."""

from typing import Final

DOMAIN: Final = "toctoc"

CONF_LIVEKIT_URL: Final = "livekit_url"
CONF_LIVEKIT_INTEGRATED: Final = "livekit_integrated"
CONF_LIVEKIT_EXTERNAL: Final = "livekit_external"
CONF_API_KEY: Final = "api_key"
CONF_API_SECRET: Final = "api_secret"
CONF_BRIDGE_DEVELOPER: Final = "bridge_developer"
CONF_BRIDGE_URL: Final = "bridge_url"
CONF_BRIDGE_SECRET: Final = "bridge_secret"

SUBENTRY_INTERCOM: Final = "intercom"
CONF_TRIGGER_ENTITY: Final = "trigger_entity"
CONF_CAMERA_ENTITY: Final = "camera_entity"
CONF_RING_TIMEOUT: Final = "ring_timeout"
CONF_GO2RTC_URL: Final = "go2rtc_url"
CONF_VIDEO_STREAM: Final = "video_stream"
CONF_AUDIO_STREAM: Final = "audio_stream"
CONF_TALK_STREAM: Final = "talk_stream"
CONF_NOTIFY_PERSONS: Final = "notify_persons"
CONF_NOTIFY_DEVICES: Final = "notify_devices"
CONF_ANSWER_WITH: Final = "answer_with"
ANSWER_HA: Final = "ha"
ANSWER_MEET: Final = "meet"
CONF_RING_WHEN_SILENT: Final = "ring_when_silent"
CONF_HAS_SCREEN: Final = "has_screen"
# Self-view: show my own camera in a small picture-in-picture rectangle while I'm on the call.
CONF_SELFVIEW: Final = "selfview"
CONF_SELFVIEW_POSITION: Final = "selfview_position"
SELFVIEW_BOTTOM_RIGHT: Final = "bas-droite"
SELFVIEW_BOTTOM_LEFT: Final = "bas-gauche"
SELFVIEW_TOP_RIGHT: Final = "haut-droite"
SELFVIEW_TOP_LEFT: Final = "haut-gauche"
SELFVIEW_POSITIONS: Final = [
    SELFVIEW_BOTTOM_RIGHT,
    SELFVIEW_BOTTOM_LEFT,
    SELFVIEW_TOP_RIGHT,
    SELFVIEW_TOP_LEFT,
]
CONF_SELFVIEW_RATIO: Final = "selfview_ratio"
DEFAULT_SELFVIEW_RATIO: Final = 0.25
CONF_FACE_TRACKING_MOBILE: Final = "face_tracking_mobile"
CONF_FACE_TRACKING_PC: Final = "face_tracking_pc"
CONF_FACE_TRACKING_DEBUG: Final = "face_tracking_debug"
CONF_QUICK_ACTION: Final = "quick_action"
CONF_QUICK_ACTION_NAME: Final = "quick_action_name"
CONF_REFRESH_IMAGE: Final = "refresh_image"
CONF_REFRESH_IMAGE_INTERVAL: Final = "refresh_image_interval"

# Entities a quick action can run, with the action that runs them.
QUICK_ACTION_SERVICES: Final = {
    "script": "turn_on",
    "scene": "turn_on",
    "button": "press",
    "input_button": "press",
    "lock": "unlock",
    "switch": "turn_on",
    "cover": "open_cover",
}

DEFAULT_RING_TIMEOUT: Final = 30
MAX_CALL_DURATION: Final = 2 * 3600
POLL_INTERVAL: Final = 2
DEFAULT_REFRESH_IMAGE_INTERVAL: Final = 5
CAPTURE_WAIT: Final = 1.0
CAPTURES_KEPT: Final = 20
CAPTURE_URL: Final = "/api/toctoc/capture"

BRIDGE_IDENTITY: Final = "toctoc-bridge"
# The bridge stays in the intercom's room: HA sends a new token before half of it is used.
BRIDGE_TOKEN_TTL: Final = 3600
BRIDGE_TOKEN_RENEW: Final = BRIDGE_TOKEN_TTL // 2
# Tokens for the permanent room are short: only enough to connect (LiveKit renews them after).
VIEWER_TOKEN_TTL: Final = 120
JOIN_TOKEN_TTL: Final = 120
# A LiveKit Meet link may be opened a little later, from a notification.
MEET_TOKEN_TTL: Final = 600
LIVEKIT_MEET_URL: Final = "https://meet.livekit.io/custom"

PANEL_URL_PATH: Final = "toctoc"
ANSWER_QUERY: Final = "repondre"
STATIC_URL: Final = "/toctoc_static"
SIGNAL_UPDATE: Final = "toctoc_update"

STATE_IDLE: Final = "idle"
STATE_RINGING: Final = "ringing"
STATE_IN_CALL: Final = "in_call"
CALL_STATES: Final = [STATE_IDLE, STATE_RINGING, STATE_IN_CALL]

# Video the bridge keeps open for each intercom, so calls show it at once.
BRIDGE_CHECK_INTERVAL: Final = 30
BRIDGE_RELEASE_TIMEOUT: Final = 2
BRIDGE_READY: Final = "ready"
BRIDGE_CONNECTING: Final = "connecting"
BRIDGE_ERROR: Final = "error"
BRIDGE_UNREACHABLE: Final = "unreachable"
BRIDGE_STATES: Final = [BRIDGE_READY, BRIDGE_CONNECTING, BRIDGE_ERROR, BRIDGE_UNREACHABLE]
# Feed and room states reported by the bridge (in French) to the sensor states.
BRIDGE_FEED_STATES: Final = {"pret": BRIDGE_READY, "connexion": BRIDGE_CONNECTING, "erreur": BRIDGE_ERROR}
BRIDGE_ROOM_STATES: Final = {"connecte": BRIDGE_READY, "connexion": BRIDGE_CONNECTING, "erreur": BRIDGE_ERROR}

EVENT_STARTED: Final = "appel_demarre"
EVENT_ANSWERED: Final = "appel_repondu"
EVENT_ENDED: Final = "appel_termine"
EVENT_MISSED: Final = "appel_manque"
EVENT_DECLINED: Final = "appel_refuse"
EVENT_TYPES: Final = [EVENT_STARTED, EVENT_ANSWERED, EVENT_ENDED, EVENT_MISSED, EVENT_DECLINED]

RESULT_ENDED: Final = "termine"
RESULT_MISSED: Final = "manque"
RESULT_CANCELLED: Final = "annule"
RESULT_DECLINED: Final = "refuse"

# Notification buttons that act without opening the app: TOCTOC_<kind>_<call key>[_<presses>].
NOTIFICATION_ACTION_EVENT: Final = "mobile_app_notification_action"
ACTION_PREFIX: Final = "TOCTOC"
ACTION_DECLINE: Final = "REFUSER"
ACTION_QUICK: Final = "ACTION"
