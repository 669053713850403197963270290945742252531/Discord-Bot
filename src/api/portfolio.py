"""
api.portfolio -- the Discord profile that the portfolio website shows.

commands/portfolio.py keeps the snapshot below up to date from the gateway,
and keep_alive.py serves it at GET /portfolio/discord. It only ever holds one
user (config.PORTFOLIO_USER_ID), and only what a profile already shows to
anyone who shares a server with them: name, avatar, badges, status, and
activities.

The shape is the same as Lanyard's (https://github.com/Phineas/lanyard), plus
the banner, accent color, and boost date that Lanyard doesn't have. That way
the website reads both the same way, and can use Lanyard while this bot
restarts.
"""

import json
import threading
import time
import urllib.error
import urllib.request

from api.tls import get_ssl_context

# Application flags: "Presence Intent" is on in the Developer Portal, for a
# verified bot and for one in fewer than 100 servers.
_GATEWAY_PRESENCE = 1 << 12
_GATEWAY_PRESENCE_LIMITED = 1 << 13

_USER_FIELDS = (
    "id", "username", "global_name", "public_flags", "avatar",
    "avatar_decoration_data", "banner", "accent_color", "collectibles",
    "display_name_styles", "primary_guild",
)
# Left out on purpose: party IDs, session IDs, and the like. Nobody needs
# those to see what you're playing.
_ACTIVITY_FIELDS = (
    "name", "details", "state", "timestamps", "assets", "application_id",
    "sync_id", "url", "emoji",
)

_lock = threading.Lock()
_snapshot = None


def presence_intent_allowed(token: str) -> bool:
    """Whether Discord lets this bot ask for presence updates.

    A bot that asks without the toggle in the Developer Portal isn't allowed
    to connect at all, so start.py checks here first. The bot then still
    starts, only without the portfolio status.
    """
    request = urllib.request.Request(
        "https://discord.com/api/v10/applications/@me",
        headers={"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (portfolio status, 1.0)"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=10, context=get_ssl_context()) as response:
                flags = int(json.load(response).get("flags") or 0)
            return bool(flags & (_GATEWAY_PRESENCE | _GATEWAY_PRESENCE_LIMITED))
        except urllib.error.HTTPError as error:
            print(f"Portfolio status: couldn't check the Presence Intent (HTTP {error.code}).")
            return False
        except (OSError, ValueError) as error:
            print(f"Portfolio status: couldn't check the Presence Intent ({error}).")
            time.sleep(attempt + 1)
    return False


def _activity(activity) -> dict:
    """A discord.py activity, back in the shape Discord sent it."""
    raw = activity.to_dict()
    data = {field: raw[field] for field in _ACTIVITY_FIELDS if raw.get(field)}
    # Spotify's to_dict() leaves the type out
    data["type"] = getattr(activity.type, "value", activity.type)
    # Too long for JavaScript as a number
    if "application_id" in data:
        data["application_id"] = str(data["application_id"])
    if "emoji" in data and data["emoji"].get("id"):
        data["emoji"] = {**data["emoji"], "id": str(data["emoji"]["id"])}
    size = (raw.get("party") or {}).get("size")
    if size:
        data["party"] = {"size": size}
    return data


def build(user: dict, member) -> dict:
    """user: the raw user object from Discord's API. member: a discord.Member, for the status and activities."""
    return {
        "discord_user": {field: user.get(field) for field in _USER_FIELDS},
        "discord_status": str(member.status),
        "active_on_discord_desktop": str(member.desktop_status) != "offline",
        "active_on_discord_mobile": str(member.mobile_status) != "offline",
        "active_on_discord_web": str(member.web_status) != "offline",
        "activities": [_activity(activity) for activity in member.activities],
        "boosting_since": member.premium_since.isoformat() if member.premium_since else None,
    }


def publish(data) -> None:
    """Replaces the snapshot. None means there's nothing to show."""
    global _snapshot
    body = None if data is None else json.dumps(
        {"success": True, "data": data}, ensure_ascii=False, separators=(",", ":")
    )
    with _lock:
        _snapshot = body


def current():
    """The snapshot as JSON text, or None."""
    with _lock:
        return _snapshot
