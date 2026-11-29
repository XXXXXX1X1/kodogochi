"""Отправка и правка сообщений-фото с аватаром питомца. file_id после первой загрузки кэшируется в meta."""
from __future__ import annotations

import logging
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardMarkup, InputMediaPhoto, LinkPreviewOptions, Message

from .art import AVATARS
from .db import Database

log = logging.getLogger("kodogochi.avatars")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


class Avatars:
    def __init__(self, db: Database, directory: Path):
        self.db, self.directory = db, directory

    def path(self, name: str) -> Path | None:
        path = self.directory / f"{name}.png"
        return path if name in AVATARS and path.is_file() else None

    def _key(self, name: str) -> str:
        return f"file_id:{name}"

    def _source(self, name: str, cached: bool = True):
        file_id = self.db.meta(self._key(name)) if cached else None
        return file_id or FSInputFile(self.path(name))

    def _remember(self, name: str, message: Message) -> None:
        if message.photo:
            self.db.set_meta(self._key(name), message.photo[-1].file_id)

    async def send(self, bot: Bot, chat_id: int, name: str, caption: str, markup: InlineKeyboardMarkup | None = None,
                   reply_to: int | None = None) -> tuple[int, bool]:
        """(message_id, с фото ли). Нет картинки: обычный текст."""
        if self.path(name) is None:
            msg = await bot.send_message(chat_id, caption, reply_markup=markup, reply_to_message_id=reply_to,
                                         link_preview_options=NO_PREVIEW)
            return msg.message_id, False
        try:
            msg = await bot.send_photo(chat_id, self._source(name), caption=caption, reply_markup=markup,
                                       reply_to_message_id=reply_to)
        except TelegramBadRequest:
            if self.db.meta(self._key(name)) is None:
                raise
            log.warning("cached file_id for %s rejected, uploading again", name)
            msg = await bot.send_photo(chat_id, self._source(name, cached=False), caption=caption,
                                       reply_markup=markup, reply_to_message_id=reply_to)
        self._remember(name, msg)
        return msg.message_id, True

    async def edit(self, bot: Bot, chat_id: int, message_id: int, has_photo: bool, old: str | None, name: str,
                   caption: str, markup: InlineKeyboardMarkup | None) -> bool:
        """Правит подпись и, если картинка сменилась, саму картинку. Возвращает, с фото ли сообщение теперь."""
        if not has_photo:
            await bot.edit_message_text(caption, chat_id=chat_id, message_id=message_id, reply_markup=markup,
                                        link_preview_options=NO_PREVIEW)
            return False
        if old == name or self.path(name) is None:
            await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=caption,
                                           reply_markup=markup)
            return True
        media = InputMediaPhoto(media=self._source(name), caption=caption)
        try:
            msg = await bot.edit_message_media(media, chat_id=chat_id, message_id=message_id, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "not modified" in str(exc) or self.db.meta(self._key(name)) is None:
                raise
            media = InputMediaPhoto(media=self._source(name, cached=False), caption=caption)
            msg = await bot.edit_message_media(media, chat_id=chat_id, message_id=message_id, reply_markup=markup)
        if isinstance(msg, Message):
            self._remember(name, msg)
        return True
