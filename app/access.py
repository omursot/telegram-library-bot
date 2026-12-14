"""Access rules for the private bot (Reza's choice: only he may ask).

Rules:
- Admins can add sources. If ADMIN_IDS is empty, nobody is admin until it is set
  (fail-closed for a private bot; the owner sets it at deploy time).
- In private mode (ALLOWED_IDS set, or PRIVATE_MODE=1), only allowed users
  (plus admins) may ask questions or see the source list.
- Questions are answered only in a private chat with the user. In groups the
  bot stays silent, so quoted source text never leaks to group members.
- /whoami is the only thing an unknown user can use: it shows them their own
  numeric Telegram id so the owner can activate them. It reveals nothing else.
"""
import os

def _ids(name: str) -> set[int]:
    return {int(x) for x in os.getenv(name, "").split(",") if x.strip().isdigit()}

def admin_ids() -> set[int]:
    return _ids("ADMIN_IDS")

def allowed_ids() -> set[int]:
    return _ids("ALLOWED_IDS")

def private_mode() -> bool:
    return os.getenv("PRIVATE_MODE", "1") == "1" or bool(allowed_ids())

def is_admin(user_id: int) -> bool:
    return user_id in admin_ids()

def is_allowed(user_id: int) -> bool:
    if is_admin(user_id):
        return True
    if not private_mode():
        return True
    return user_id in allowed_ids()

def can_ask(user_id: int, chat_type: str) -> bool:
    """chat_type: telegram Chat.type ('private', 'group', 'supergroup', 'channel')."""
    if chat_type != "private":
        return False
    return is_allowed(user_id)

def can_see_sources(user_id: int, chat_type: str) -> bool:
    return can_ask(user_id, chat_type)

def can_add_source(user_id: int, chat_type: str) -> bool:
    return chat_type == "private" and is_admin(user_id)
