import hashlib
import json
import secrets

from aiogram.types import Message, Update
from cryptography.fernet import Fernet


class Vault:
    def __init__(self, key):
        self.fernet = Fernet(key.encode())

    def seal(self, value: str) -> str:
        return self.fernet.encrypt(value.encode()).decode()

    def open(self, value: str) -> str:
        return self.fernet.decrypt(value.encode()).decode()

    def seal_json(self, value):
        return self.seal(json.dumps(value, ensure_ascii=False))

    def open_json(self, value):
        return json.loads(self.open(value))


def state_digest(state: str):
    return hashlib.sha256(state.encode()).hexdigest()


def valid_secret(actual: str, expected: str):
    return secrets.compare_digest(actual, expected)


def authorized(update: Update, owner_id: int):
    if update.callback_query:
        cb = update.callback_query
        message = cb.message
        return (
            cb.from_user.id == owner_id
            and isinstance(message, Message)
            and message.chat.type == "private"
            and message.chat.id == owner_id
        )
    message = update.message
    return bool(
        message
        and message.from_user
        and message.from_user.id == owner_id
        and message.chat.type == "private"
        and message.chat.id == owner_id
    )
