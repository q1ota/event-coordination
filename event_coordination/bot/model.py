from dataclasses import dataclass
from typing import Protocol, Sequence

from ..identity.chat_access import ChatKind


@dataclass(frozen=True)
class Incoming:
    sender: int
    key: str
    text: str = ""
    callback: str = ""
    photo: str = ""
    message_id: int | None = None


@dataclass(frozen=True)
class Button:
    label: str
    callback: str


@dataclass(frozen=True)
class Reply:
    text: str
    buttons: tuple[Button, ...] = ()
    replace: bool = False


@dataclass(frozen=True)
class ConsentText:
    version: str
    text: str


@dataclass(frozen=True)
class Chat:
    kind: ChatKind
    scope_id: str
    title: str


class ChatDirectory(Protocol):
    def list_chats(self) -> Sequence[Chat]:
        """Return registered chat metadata to the bot's trusted process."""

    def join_url(self, sender: int, chat: Chat) -> str | None:
        """U4 rechecks authorization and issues a link that requires join approval."""


@dataclass(frozen=True)
class ConfiguredChats:
    chats: tuple[Chat, ...] = ()

    def list_chats(self):
        return self.chats

    def join_url(self, sender, chat):
        return None
