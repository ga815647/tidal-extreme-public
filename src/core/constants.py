"""Player settings and audio defaults."""


class PlayMode:
    LOOP = 0
    ONE = 1
    SHUFFLE = 2
    SMART = 3


class AudioLatency:
    OPTIONS = ["Safe (400ms)", "Standard (100ms)", "Low Latency (40ms)", "Aggressive (20ms)"]
    MAP = {
        "Safe (400ms)":      (400, 40),
        "Standard (100ms)":  (100, 10),
        "Low Latency (40ms)": (40, 4),
        "Aggressive (20ms)": (20, 2)
    }


USB_CLOCK_DEFAULT = "Push"
USB_CLOCK_MODE_MAP = {"Push": 0, "Pull": 1}


class AlsaMmapRealtimePriority:
    DEFAULT_LABEL = "Recommended (60)"
    DEFAULT_VALUE = 60
    OPTIONS = ["Off", "Low (40)", "Recommended (60)", "High (70)", "Very High (80)"]
    MAP = {
        "Off": 0,
        "Low (40)": 40,
        "Recommended (60)": 60,
        "High (70)": 70,
        "Very High (80)": 80,
    }


class CacheSettings:
    DEFAULT_MAX_MB = 300
    DEFAULT_MAX_DAYS = 30
    DEFAULT_AUDIO_TRACKS = 20
