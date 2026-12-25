"""Fixed filesystem locations shared by the agent and the privileged Asterisk wrapper."""

import re

ALERTS_DIR = "/var/lib/skywarnplus-remote/alerts"
DEFAULT_TAIL_DIR = "/var/lib/skywarnplus-remote/tail"
DEFAULT_TONE_DIR = "/var/lib/skywarnplus-remote/tones"
DEFAULT_ID_DIR = "/var/lib/skywarnplus-remote/id"
REQUESTS_DIR = "/var/lib/skywarnplus-remote/requests"
AGENT_PATH = "/usr/libexec/skywarnplus-remote/agent"
DESCRIBE_REQUEST_PATH = "/usr/libexec/skywarnplus-remote/describe-request"
SKYDESCRIBE_CONF_PATH = "/etc/asterisk/custom/rpt/skydescribe.conf"
ASTERISK_CTL_PATH = "/usr/libexec/skywarnplus-remote/asterisk-ctl"
AGENT_CONF_PATH = "/etc/skywarnplus-remote/agent.conf"
AUTHORIZED_KEYS_PATH = "/var/lib/skywarnplus-remote/.ssh/authorized_keys"
ASTERISK_BINARY = "/usr/sbin/asterisk"
SERVICE_USER = "skywarn"
ASTERISK_USER = "asterisk"

AUDIO_EXTENSIONS = ("wav", "ulaw", "ul", "gsm")
ASSET_KINDS = ("tail", "tone", "id")
# Audio file names: no path separators, no leading dot (temporary uploads start with ".").
ALERT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(?:wav|ulaw|ul|gsm)$")
ALERT_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
STAGED_ASSET_RE = re.compile(r"^\.asset-[A-Za-z0-9._-]{1,64}$")
NODE_RE = re.compile(r"^[1-9][0-9]{0,8}$")
PLAYBACK_MODES = ("local", "global")
# DTMF SkyDescribe requests queued for the central server: ``req-<epoch>-<8 hex>.json``.
REQUEST_NAME_RE = re.compile(r"^req-[0-9]{10}-[0-9a-f]{8}\.json$")
# Alert indexes 1-9 (DTMF 841-849).
DESCRIBE_INDEX_MIN = 1
DESCRIBE_INDEX_MAX = 9
