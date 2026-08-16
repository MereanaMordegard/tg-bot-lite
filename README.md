# tg-bot-lite

Минимальный клиент Telegram Bot API на aiohttp — для случаев, когда полноценный
фреймворк не помещается в память.

## Зачем

На VPS с 1 vCPU и 400 МБ свободной памяти:

| | RSS на старте | что даёт |
|---|---|---|
| `import aiogram` 3.30 | **358 МБ** | FSM, роутинг, фильтры, middleware, 437 pydantic-моделей |
| этот модуль | **~2 МБ** | вызов методов Bot API, повтор при flood control, разбор отказов |

Если бот рассылает уведомления и выдаёт инвайты, а диалог живёт в Mini App —
фреймворк оплачивается памятью, которой нет. Асинхронность от замены не страдает:
её даёт `asyncio`, а не библиотека.

Проверено в продакшене: портал жилого комплекса, 1100+ пользователей,
649 запросов/с на одном vCPU вместе с веб-сервером Mini App.

## Установка

Зависимость одна — `aiohttp`. Скопируйте `tg_bot_lite.py` в проект.

```bash
pip install aiohttp
```

## Использование

```python
import aiohttp
from tg_bot_lite import TelegramClient, TelegramError, button, keyboard

async with aiohttp.ClientSession() as session:
    tg = TelegramClient(TOKEN, session=session)

    await tg.send_message(chat_id, "<b>Привет</b>")

    await tg.send_message(
        chat_id, "Заявка одобрена",
        reply_markup=keyboard([button("Открыть", web_app="https://example.com/app")]))
```

Сессию можно передать свою — тогда клиент разделит её с остальным приложением
и не станет заводить второй пул соединений. Не передадите — создаст свою и
закроет за собой.

## Что внутри, кроме обёртки

**Разбор «этому человеку писать нельзя».** Telegram сообщает об этом полудюжиной
разных формулировок под двумя кодами — 400 и 403:

```
Forbidden: bot was blocked by the user
Forbidden: bot can't initiate conversation with a user
Forbidden: user is deactivated
Bad Request: chat not found
Bad Request: PEER_ID_INVALID
Bad Request: user not found
```

Проверять их по одной — верный способ однажды счесть недоступного человека
доступным. `TelegramError.cannot_reach_user` закрывает все сразу:

```python
try:
    await tg.send_message(user_id, text)
except TelegramError as e:
    if e.cannot_reach_user:
        pass          # ограничение платформы, не сбой кода
    else:
        raise
```

**Повтор при flood control** — по `retry_after` из ответа Telegram, а не слепым
`sleep`. Сетевые сбои повторяются с нарастающей паузой.

**Любой метод Bot API по имени.** Обёртки написаны для частых вызовов, остальное
доступно напрямую — включая то, что вышло вчера и ещё не попало ни в одну
библиотеку:

```python
await tg.call("setChatMenuButton", chat_id=chat_id, menu_button={"type": "commands"})
```

## Чего здесь нет

FSM, роутера, фильтров, диспетчера, парсинга обновлений. Если нужен диалоговый
бот с состояниями — берите aiogram, он для этого и сделан. Этот модуль для
другого случая: доставка уведомлений и работа с чатами при жёстком лимите памяти.

## Лицензия

MIT.
