"""Минимальный клиент Telegram Bot API поверх aiohttp.

Зачем он существует. На VPS с 1 vCPU и 400 МБ свободной памяти `import aiogram`
3.30 занимает 358 МБ RSS — библиотека строит 437 pydantic-моделей на старте.
Для бота, которому нужно отправлять сообщения и выдавать инвайты, это вся
доступная память ради функциональности, которая не используется: FSM, роутинг,
фильтры, middleware.

Этот модуль делает то же самое поверх aiohttp за ~50 МБ вместе с данными
приложения. Асинхронность от замены не страдает — её даёт asyncio, а не aiogram.

Что здесь есть и чего в тонких обёртках обычно нет:

  * повтор при flood control с учётом retry_after, а не слепой sleep;
  * разбор отказов «этому человеку писать нельзя» — Telegram выдаёт их
    полудюжиной разных формулировок под двумя кодами, и пропустить одну
    означает счесть недоступного человека доступным (см. UNREACHABLE_ERRORS);
  * методы Bot API вызываются по имени, поэтому новое из свежего релиза
    доступно сразу, без ожидания обновления библиотеки.

Проверено в продакшене: портал жилого комплекса, 1100+ пользователей,
649 запросов/с на одном vCPU.

    async with aiohttp.ClientSession() as session:
        tg = TelegramClient(TOKEN, session=session)
        await tg.send_message(chat_id, "<b>Привет</b>")

Лицензия: MIT.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

log = logging.getLogger("tg_bot_lite")

API_URL = "https://api.telegram.org/bot{token}/{method}"


# Отказ «этому человеку писать нельзя» Telegram выдаёт полудюжиной разных
# формулировок и под двумя разными кодами — 400 и 403. Список собран целиком
# намеренно: пропустить хоть одну фразу означает счесть человека доступным.
# Так и вышло 15 августа. Тому, кто ни разу не нажимал «Старт», Telegram
# отвечает «Bad Request: PEER_ID_INVALID», а код знал только про «chat not
# found». Заслон «сначала запустите бота» пропускал ровно тех, ради кого он
# написан, — пришедших по ссылке из чата, — и заявка одобрялась в пустоту:
# ссылка на чат секции сгорала, не дойдя до жильца.
UNREACHABLE_ERRORS = (
    "bot was blocked by the user",
    "bot can't initiate conversation with a user",
    "user is deactivated",
    "chat not found",
    "peer_id_invalid",
    "user not found",
)


class TelegramError(RuntimeError):
    def __init__(self, method: str, code: int | None, description: str, retry_after: int | None = None):
        super().__init__(f"{method}: [{code}] {description}")
        self.method = method
        self.code = code
        self.description = description
        self.retry_after = retry_after

    @property
    def cannot_reach_user(self) -> bool:
        """Боту не дадут написать этому человеку, пока он сам не начнёт диалог.

        Единственная проверка на все случаи: заблокировал, удалил аккаунт,
        не нажимал «Старт». Для отправителя это одно и то же — сообщение не дойдёт.
        Различать их незачем, а забыть одну формулировку — легко.
        """
        if self.code not in (400, 403):
            return False
        low = self.description.lower()
        return any(marker in low for marker in UNREACHABLE_ERRORS)


class TelegramClient:
    """Минимальный async-клиент. Одна сессия на процесс, повтор при flood control."""

    def __init__(self, token: str, session: aiohttp.ClientSession | None = None,
                 max_retries: int = 3, timeout: float = 30.0):
        self._token = token
        self._session = session
        self._own_session = session is None
        self._max_retries = max_retries
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def __aenter__(self) -> "TelegramClient":
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def close(self) -> None:
        if self._own_session and self._session and not self._session.closed:
            await self._session.close()

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
            self._own_session = True
        return self._session

    # ------------------------------------------------------------------
    #  Ядро
    # ------------------------------------------------------------------

    async def call(self, method: str, **params: Any) -> Any:
        """Вызвать метод Bot API. None-параметры отбрасываются."""
        payload = {k: v for k, v in params.items() if v is not None}
        url = API_URL.format(token=self._token, method=method)

        for attempt in range(self._max_retries + 1):
            try:
                async with self.session.post(url, json=payload) as resp:
                    data = await resp.json()
            except aiohttp.ClientError as exc:
                if attempt == self._max_retries:
                    raise TelegramError(method, None, f"сеть: {exc}") from exc
                await asyncio.sleep(1.5 * (attempt + 1))
                continue

            if data.get("ok"):
                return data.get("result")

            code = data.get("error_code")
            desc = data.get("description", "")
            retry_after = (data.get("parameters") or {}).get("retry_after")

            # Flood control: Telegram сам говорит, сколько подождать
            if retry_after and attempt < self._max_retries:
                log.warning("%s: flood control, жду %s с", method, retry_after)
                await asyncio.sleep(retry_after + 0.5)
                continue
            # 5xx на стороне Telegram — есть смысл повторить
            if code and 500 <= code < 600 and attempt < self._max_retries:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue

            raise TelegramError(method, code, desc, retry_after)

        raise TelegramError(method, None, "исчерпаны попытки")

    # ------------------------------------------------------------------
    #  Сообщения
    # ------------------------------------------------------------------

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def send_message(self, chat_id: int | str, text: str, *, parse_mode: str = "HTML",
                           reply_markup: dict | None = None, reply_to_message_id: int | None = None,
                           message_thread_id: int | None = None, disable_notification: bool | None = None,
                           receiver_user_id: int | None = None,
                           disable_web_page_preview: bool = True) -> dict:
        """Отправить сообщение.

        receiver_user_id (Bot API 10.2) делает сообщение в группе эфемерным:
        его видит только указанный участник. Telegram не гарантирует доставку, если
        пользователь офлайн, — поэтому на нём нельзя строить критичные сценарии.
        """
        return await self.call(
            "sendMessage", chat_id=chat_id, text=text, parse_mode=parse_mode,
            reply_markup=reply_markup, reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id, disable_notification=disable_notification,
            receiver_user_id=receiver_user_id,
            link_preview_options={"is_disabled": True} if disable_web_page_preview else None)

    async def send_rich_message(self, chat_id: int | str, markdown: str, *,
                                message_thread_id: int | None = None,
                                disable_notification: bool | None = None,
                                reply_markup: dict | None = None) -> dict:
        """Отправить сообщение полноценным Markdown (sendRichMessage).

        Обычный sendMessage понимает только подмножество HTML: жирный, курсив,
        ссылки. Заголовки, разделители и списки в нём не существуют — их
        приходится вырезать, и выжимка теряет структуру.

        Rich Message рендерит Markdown целиком: ## заголовки, --- разделители,
        списки. Именно им старый summary-bot и отправлял утреннюю выжимку, и
        именно поэтому она выглядела богаче нашей.
        """
        return await self.call(
            "sendRichMessage", chat_id=chat_id,
            rich_message={"markdown": markdown},
            message_thread_id=message_thread_id,
            disable_notification=disable_notification,
            reply_markup=reply_markup)

    async def send_photo(self, chat_id: int | str, photo: str, *, caption: str | None = None,
                         parse_mode: str = "HTML", reply_markup: dict | None = None,
                         message_thread_id: int | None = None) -> dict:
        return await self.call("sendPhoto", chat_id=chat_id, photo=photo, caption=caption,
                               parse_mode=parse_mode, reply_markup=reply_markup,
                               message_thread_id=message_thread_id)

    async def send_document(self, chat_id: int | str, document: Any, *, caption: str | None = None,
                            filename: str | None = None, parse_mode: str = "HTML") -> dict:
        """Документ можно слать как file_id/URL (json) или как байты (multipart)."""
        if isinstance(document, (bytes, bytearray)):
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            if caption:
                form.add_field("caption", caption)
                form.add_field("parse_mode", parse_mode)
            form.add_field("document", bytes(document),
                           filename=filename or "file.bin",
                           content_type="application/octet-stream")
            url = API_URL.format(token=self._token, method="sendDocument")
            async with self.session.post(url, data=form) as resp:
                data = await resp.json()
            if not data.get("ok"):
                raise TelegramError("sendDocument", data.get("error_code"), data.get("description", ""))
            return data["result"]
        return await self.call("sendDocument", chat_id=chat_id, document=document,
                               caption=caption, parse_mode=parse_mode)

    async def edit_message_text(self, chat_id: int | str, message_id: int, text: str, *,
                                parse_mode: str = "HTML", reply_markup: dict | None = None) -> Any:
        return await self.call("editMessageText", chat_id=chat_id, message_id=message_id,
                               text=text, parse_mode=parse_mode, reply_markup=reply_markup)

    async def delete_message(self, chat_id: int | str, message_id: int) -> Any:
        return await self.call("deleteMessage", chat_id=chat_id, message_id=message_id)

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None,
                                    show_alert: bool = False) -> Any:
        return await self.call("answerCallbackQuery", callback_query_id=callback_query_id,
                               text=text, show_alert=show_alert)

    # ------------------------------------------------------------------
    #  Чаты, членство, инвайты
    # ------------------------------------------------------------------

    async def get_chat_member(self, chat_id: int | str, user_id: int) -> dict:
        return await self.call("getChatMember", chat_id=chat_id, user_id=user_id)

    async def is_chat_member(self, chat_id: int | str, user_id: int) -> bool:
        try:
            member = await self.get_chat_member(chat_id, user_id)
        except TelegramError:
            return False
        status = member.get("status")
        if status in ("creator", "administrator", "member"):
            return True
        return status == "restricted" and bool(member.get("is_member"))

    async def get_chat_member_count(self, chat_id: int | str) -> int:
        return await self.call("getChatMemberCount", chat_id=chat_id)

    async def create_chat_invite_link(self, chat_id: int | str, *, name: str | None = None,
                                      member_limit: int = 1,
                                      expire_date: int | None = None) -> dict:
        """member_limit=1 по умолчанию — личная одноразовая ссылка каждому.

        Со старым лимитом 2 одна ссылка пускала двоих, из-за чего в чатах оказались
        58 человек, которых бот никогда не видел. Переиспользование чужой ссылки для
        второго жителя квартиры убрано из логики полностью, а не только уменьшено число.
        """
        return await self.call("createChatInviteLink", chat_id=chat_id, name=name,
                               member_limit=member_limit, expire_date=expire_date)

    async def revoke_chat_invite_link(self, chat_id: int | str, invite_link: str) -> Any:
        return await self.call("revokeChatInviteLink", chat_id=chat_id, invite_link=invite_link)

    async def restrict_chat_member(self, chat_id: int | str, user_id: int,
                                   permissions: dict, until_date: int | None = None) -> Any:
        return await self.call("restrictChatMember", chat_id=chat_id, user_id=user_id,
                               permissions=permissions, until_date=until_date)

    async def ban_chat_member(self, chat_id: int | str, user_id: int,
                              revoke_messages: bool = False) -> Any:
        return await self.call("banChatMember", chat_id=chat_id, user_id=user_id,
                               revoke_messages=revoke_messages)

    async def unban_chat_member(self, chat_id: int | str, user_id: int,
                                only_if_banned: bool = True) -> Any:
        return await self.call("unbanChatMember", chat_id=chat_id, user_id=user_id,
                               only_if_banned=only_if_banned)

    async def kick_chat_member(self, chat_id: int | str, user_id: int,
                               forever: bool = False) -> bool:
        """Убрать человека из чата.

        В Bot API нет метода «выгнать»: есть только «забанить». Разница в том,
        что после бана человек не может вернуться даже по новой ссылке.
        Поэтому по умолчанию сразу снимаем бан — так получается именно
        исключение из чата, а не чёрный список. forever=True оставляет бан,
        если человека нужно не пустить обратно.
        """
        await self.ban_chat_member(chat_id, user_id)
        if not forever:
            await self.unban_chat_member(chat_id, user_id)
        return True

    async def get_chat(self, chat_id: int | str) -> dict:
        return await self.call("getChat", chat_id=chat_id)

    async def can_manage_chat(self, chat_id: int | str) -> dict:
        """Может ли бот распоряжаться этим чатом: выдавать ссылки и исключать.

        Нужна для настроек: без этой проверки владелец узнаёт об отсутствии
        прав только в момент, когда исключение не сработало.
        """
        try:
            me = await self.get_me()
            member = await self.get_chat_member(chat_id, me["id"])
        except TelegramError as exc:
            return {"ok": False, "status": "нет доступа", "error": exc.description}
        status = member.get("status")
        return {
            "ok": status == "administrator",
            "status": {"administrator": "администратор", "member": "обычный участник",
                       "left": "не в чате", "kicked": "заблокирован"}.get(status, status),
            "can_invite": bool(member.get("can_invite_users")),
            "can_restrict": bool(member.get("can_restrict_members")),
        }

    # ------------------------------------------------------------------
    #  Файлы
    # ------------------------------------------------------------------

    async def get_file(self, file_id: str) -> dict:
        return await self.call("getFile", file_id=file_id)

    async def download_file(self, file_path: str) -> bytes:
        url = f"https://api.telegram.org/file/bot{self._token}/{file_path}"
        async with self.session.get(url) as resp:
            resp.raise_for_status()
            return await resp.read()

    # ------------------------------------------------------------------
    #  Webhook
    # ------------------------------------------------------------------

    async def set_webhook(self, url: str, secret_token: str, *,
                          allowed_updates: list[str] | None = None,
                          drop_pending_updates: bool = False) -> Any:
        return await self.call(
            "setWebhook", url=url, secret_token=secret_token,
            allowed_updates=allowed_updates or
                ["message", "callback_query", "chat_member", "my_chat_member",
                 "message_reaction", "edited_message"],
            drop_pending_updates=drop_pending_updates,
            max_connections=20)

    async def delete_webhook(self, drop_pending_updates: bool = False) -> Any:
        return await self.call("deleteWebhook", drop_pending_updates=drop_pending_updates)

    async def get_webhook_info(self) -> dict:
        return await self.call("getWebhookInfo")


# ----------------------------------------------------------------------
#  Хелперы разметки
# ----------------------------------------------------------------------

def button(text: str, *, callback_data: str | None = None, url: str | None = None,
           web_app: str | None = None) -> dict:
    """Кнопка под сообщением.

    web_app открывает Mini App сразу на нужном экране — так уведомление ведёт
    в интерфейс, а не предлагает отвечать боту текстом. Важно: web_app работает
    только в личной переписке; в группе Telegram отвергает такую кнопку целиком
    (BUTTON_TYPE_INVALID), там нужен обычный url вида t.me/<bot>?startapp=<screen>.
    """
    b: dict[str, Any] = {"text": text}
    if callback_data:
        b["callback_data"] = callback_data
    if url:
        b["url"] = url
    if web_app:
        b["web_app"] = {"url": web_app}
    return b


def keyboard(*rows: list[dict]) -> dict:
    return {"inline_keyboard": [r for r in rows if r]}
