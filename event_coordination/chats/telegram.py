"""Group operations on top of the existing TelegramClient.call HTTP transport."""

from dataclasses import dataclass

from ..bot.telegram import object_value
from ..errors import ValidationError

BIND_RIGHTS = ("can_invite_users", "can_restrict_members")


def _chat_id(value):
    if type(value) is not int or value >= 0:
        raise ValidationError("Telegram group chat_id must be a negative integer")
    return value


def _user_id(value):
    if type(value) is not int or value <= 0:
        raise ValidationError("Telegram user_id must be a positive integer")
    return value


@dataclass(frozen=True)
class BotChatInspection:
    bot_id: int
    username: str
    chat_id: int
    chat_type: str
    title: str
    status: str
    can_invite_users: bool
    can_restrict_members: bool

    @property
    def bindable(self) -> bool:
        if self.chat_type != "supergroup":
            return False
        if self.status == "creator":
            return True
        return (
            self.status == "administrator"
            and self.can_invite_users
            and self.can_restrict_members
        )

    def missing_rights(self) -> tuple[str, ...]:
        if self.chat_type != "supergroup":
            return ("supergroup",)
        if self.status == "creator":
            return ()
        if self.status != "administrator":
            return ("administrator",)
        return tuple(name for name in BIND_RIGHTS if not getattr(self, name))


class GroupBot:
    """Trusted group adapter. Does not poll getUpdates."""

    def __init__(self, client):
        self.client = client

    def get_me(self):
        return self.client.call("getMe")

    def get_chat(self, chat_id):
        return self.client.call("getChat", {"chat_id": _chat_id(chat_id)})

    def get_chat_administrators(self, chat_id):
        return self.client.call("getChatAdministrators", {"chat_id": _chat_id(chat_id)})

    def get_chat_member(self, chat_id, user_id):
        return self.client.call(
            "getChatMember",
            {"chat_id": _chat_id(chat_id), "user_id": _user_id(user_id)},
        )

    def create_chat_invite_link(self, chat_id, *, creates_join_request=True, name=""):
        params = {
            "chat_id": _chat_id(chat_id),
            "creates_join_request": bool(creates_join_request),
        }
        if name:
            params["name"] = name
        return self.client.call("createChatInviteLink", params)

    def revoke_chat_invite_link(self, chat_id, invite_link):
        if not isinstance(invite_link, str) or not invite_link.strip():
            raise ValidationError("invite_link is required")
        return self.client.call(
            "revokeChatInviteLink",
            {"chat_id": _chat_id(chat_id), "invite_link": invite_link.strip()},
        )

    def ban_chat_member(self, chat_id, user_id):
        return self.client.call(
            "banChatMember",
            {"chat_id": _chat_id(chat_id), "user_id": _user_id(user_id)},
        )

    def unban_chat_member(self, chat_id, user_id, *, only_if_banned=True):
        return self.client.call(
            "unbanChatMember",
            {
                "chat_id": _chat_id(chat_id),
                "user_id": _user_id(user_id),
                "only_if_banned": bool(only_if_banned),
            },
        )

    def approve_chat_join_request(self, chat_id, user_id):
        return self.client.call(
            "approveChatJoinRequest",
            {"chat_id": _chat_id(chat_id), "user_id": _user_id(user_id)},
        )

    def decline_chat_join_request(self, chat_id, user_id):
        return self.client.call(
            "declineChatJoinRequest",
            {"chat_id": _chat_id(chat_id), "user_id": _user_id(user_id)},
        )

    def restrict_chat_member(self, chat_id, user_id, permissions):
        if not isinstance(permissions, dict):
            raise ValidationError("permissions must be an object")
        return self.client.call(
            "restrictChatMember",
            {
                "chat_id": _chat_id(chat_id),
                "user_id": _user_id(user_id),
                "permissions": permissions,
            },
        )

    def set_chat_permissions(self, chat_id, permissions):
        """Default member permissions. Does not delete history or members."""
        if not isinstance(permissions, dict):
            raise ValidationError("permissions must be an object")
        return self.client.call(
            "setChatPermissions",
            {"chat_id": _chat_id(chat_id), "permissions": permissions},
        )

    def inspect(self, chat_id) -> BotChatInspection:
        """Verify the bot, chat type and administrative rights needed to bind a group."""
        chat_id = _chat_id(chat_id)
        me = object_value(self.get_me())
        bot_id = me.get("id")
        if type(bot_id) is not int or bot_id <= 0:
            raise ValidationError("getMe did not return a bot id")
        chat = object_value(self.get_chat(chat_id))
        title = chat.get("title")
        chat_type = chat.get("type")
        returned_id = chat.get("id")
        if returned_id is not None and returned_id != chat_id:
            raise ValidationError("getChat returned a different chat")
        if not isinstance(title, str) or not title.strip():
            raise ValidationError("Telegram chat title is required")
        if not isinstance(chat_type, str):
            raise ValidationError("Telegram chat type is required")
        administrators = self.get_chat_administrators(chat_id)
        if not isinstance(administrators, list):
            raise ValidationError("getChatAdministrators must return a list")
        listed = any(
            object_value(object_value(row).get("user")).get("id") == bot_id
            for row in administrators
        )
        member = object_value(self.get_chat_member(chat_id, bot_id))
        status = member.get("status")
        if not isinstance(status, str):
            raise ValidationError("getChatMember did not return a status")
        if not listed and status != "creator":
            raise ValidationError("The bot is not listed among chat administrators")
        if status == "creator":
            can_invite = can_restrict = True
        else:
            can_invite = member.get("can_invite_users") is True
            can_restrict = member.get("can_restrict_members") is True
        username = me.get("username")
        return BotChatInspection(
            bot_id=bot_id,
            username=username if isinstance(username, str) else "",
            chat_id=chat_id,
            chat_type=chat_type,
            title=title.strip(),
            status=status,
            can_invite_users=can_invite,
            can_restrict_members=can_restrict,
        )

    def require_bindable(self, chat_id) -> BotChatInspection:
        inspection = self.inspect(chat_id)
        missing = inspection.missing_rights()
        if missing:
            raise ValidationError(
                "The bot cannot be bound to this chat until these conditions hold: "
                + ", ".join(missing)
            )
        return inspection
