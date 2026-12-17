"""Symmetric encryption for Telethon sessions and pending login data."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class SessionCipher:
    """Encrypts/decrypts short strings with a Fernet key from the environment."""

    def __init__(self, key: str) -> None:
        try:
            self._fernet = Fernet(key.encode("ascii"))
        except Exception as exc:  # cryptography raises several exception types
            raise ValueError("SESSION_ENCRYPTION_KEY noto‘g‘ri Fernet kaliti.") from exc

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Shifrlangan ma’lumotni ochib bo‘lmadi (kalit o‘zgargan bo‘lishi mumkin).") from exc
