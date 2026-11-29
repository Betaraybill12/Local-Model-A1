"""Small text helpers shared by the finder modules (no third-party imports)."""


def format_duration(seconds) -> str:
    """Seconds -> 'm:ss', or 'h:mm:ss' from one hour up. Empty string for missing or invalid values."""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
