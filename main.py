import asyncio
import json
import logging
import os
import re
import signal
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from playwright.async_api import async_playwright
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ───────────────────────────── Настройки ─────────────────────────────

WEBINAR_URL = os.getenv("WEBINAR_URL", "").strip()
PROFILE_DIR = os.getenv("PROFILE_DIR", "/data/profile")
SCHEDULE_FILE = os.getenv("SCHEDULE_FILE", "/data/schedule.json")
BOT_NAME = os.getenv("BOT_NAME", "").strip() or "alexandr A"

JOIN_TIMEOUT = int(os.getenv("JOIN_TIMEOUT", "240"))
JOIN_ATTEMPTS = int(os.getenv("JOIN_ATTEMPTS", "3"))
JOIN_EARLY_MIN = int(os.getenv("JOIN_EARLY_MIN", "2"))
REMIND_BEFORE_MIN = int(os.getenv("REMIND_BEFORE_MIN", "10"))
WATCH_INTERVAL = int(os.getenv("WATCH_INTERVAL", "30"))
DEFAULT_DURATION = int(os.getenv("DEFAULT_DURATION", "90"))

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
except Exception:
    TZ = timezone(timedelta(hours=3))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# ─────────────────── Что бот умеет распознавать на странице ───────────────────

# Кнопки, которые закрывают предупреждения внутри модальных окон
DIALOG_DISMISS = re.compile(
    r"^\s*(Понятно|Хорошо|ОК|OK|Ок|Закрыть|Продолжить|Пропустить|Не сейчас|Готово|Далее|"
    r"Принять|Разрешить|Продолжить без .*|Войти без .*|Got it|Dismiss|Continue|Accept)\s*$",
    re.I,
)
# Безопасные кнопки вне модалок (без «Закрыть» — крестик закрывает экран входа)
SAFE_DISMISS = re.compile(
    r"^\s*(Понятно|Хорошо|Продолжить без .*|Войти без .*|Принять все|Принять|Got it)\s*$",
    re.I,
)
# Финальная кнопка входа в звонок
JOIN_BUTTON = re.compile(
    r"^\s*((Подключиться|Присоединиться)(\s+к\s+(встрече|звонку|конференции))?|Войти во встречу|"
    r"Войти как гость|Войти в звонок|Join|Join now|Ask to join)\s*$",
    re.I,
)
# Промежуточные кнопки/ссылки: страница вебинара → Телемост → браузерная версия
ENTRY_BUTTON = re.compile(
    r"^\s*(Продолжить в браузере|Открыть в браузере|Войти в браузере|Войти через браузер|"
    r"Продолжить в веб-версии|Открыть веб-версию|Перейти к вебинару|Перейти на вебинар|"
    r"Войти на вебинар|Войти в вебинар|Присоединиться к вебинару|Подключиться к вебинару|"
    r"Перейти в Телемост|Открыть в Телемосте|Открыть встречу|Перейти к встрече|"
    r"Смотреть трансляцию|Смотреть вебинар|Перейти к трансляции|"
    r"Continue in browser|Open in browser|Join in browser|Join on the web)\s*$",
    re.I,
)
LEAVE_BUTTON = re.compile(
    r"(Покинуть|Выйти из встречи|Выйти из звонка|Отключиться|Завершить звонок|Leave)",
    re.I,
)
MIC_ON_BUTTON = re.compile(r"(Выключить микрофон|Отключить микрофон|Mute|Turn off microphone)", re.I)
CAM_ON_BUTTON = re.compile(r"(Выключить камеру|Отключить камеру|Turn off camera|Stop video)", re.I)
NAME_INPUT = re.compile(r"(имя|name|как вас|представьтесь)", re.I)

WAITING_TEXT = re.compile(
    r"(зал ожидания|ожидайте|организатор скоро|вас впустят|ждём организатора|"
    r"скоро вас пустят|встреча ещё не началась|waiting room)",
    re.I,
)
FATAL_TEXT = re.compile(
    r"(встреча не найдена|встреча завершена|встреча закончилась|"
    r"ссылка недействительна|не существует|meeting has ended)",
    re.I,
)

DIALOG_SELECTOR = '[role="dialog"], [role="alertdialog"], [aria-modal="true"]'

VISIBLE_BUTTONS_JS = """
() => Array.from(document.querySelectorAll('button,[role=button],a,input[type=submit]'))
  .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
  .map(e => (e.innerText || e.value || e.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' '))
  .filter(t => t && t.length < 60)
"""


@dataclass
class JoinResult:
    ok: bool
    state: str
    details: str
    critical: bool = False


# ───────────────────────────── Браузер ─────────────────────────────


class Browser:
    def __init__(self, playwright):
        self.playwright = playwright
        self.context = None
        self.page = None
        self.lock = asyncio.Lock()
        self.action_lock = asyncio.Lock()
        self.stopping = asyncio.Event()
        self.joining = False

    @property
    def busy(self):
        return self.joining or self.action_lock.locked()

    async def run(self):
        while not self.stopping.is_set():
            context = None
            try:
                display = os.environ.get("DISPLAY")
                use_headless = os.name == "posix" and not display and os.uname().sysname == "Linux"
                log.info(
                    "Запускаем Chromium (DISPLAY=%s, headless=%s)...",
                    display or "нет",
                    use_headless,
                )
                context = await self.playwright.chromium.launch_persistent_context(
                    user_data_dir=PROFILE_DIR,
                    headless=use_headless,
                    viewport={"width": 1365, "height": 768},
                    locale="ru-RU",
                    permissions=["notifications"],
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--deny-permission-prompts",
                        "--autoplay-policy=no-user-gesture-required",
                        "--disable-features=ExternalProtocolDialog",
                    ],
                )
                context.on("page", self._on_new_page)
                for existing in context.pages:
                    self._watch_page(existing)
                page = context.pages[0] if context.pages else await context.new_page()

                async with self.lock:
                    self.context = context
                    self.page = page

                if WEBINAR_URL:
                    try:
                        await page.goto(WEBINAR_URL, wait_until="domcontentloaded", timeout=90000)
                    except Exception as e:
                        log.warning("Ошибка загрузки стартовой страницы: %s", e)

                log.info("Chromium работает.")
                await context.wait_for_event("close", timeout=0)

            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка Chromium")
            finally:
                async with self.lock:
                    if self.context is context:
                        self.context = None
                        self.page = None
                if context:
                    try:
                        await context.close()
                    except Exception:
                        pass

            if not self.stopping.is_set():
                log.info("Перезапуск через 5 секунд...")
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass

    # ───────── Вкладки: всегда работаем с самой свежей ─────────

    def _watch_page(self, page):
        page.on("dialog", lambda d: asyncio.ensure_future(self._accept_dialog(d)))
        page.on("close", lambda _: self._on_page_closed(page))

    @staticmethod
    async def _accept_dialog(dialog):
        try:
            await dialog.accept()
        except Exception:
            pass

    def _on_new_page(self, page):
        log.info("Открылась новая вкладка — переключаюсь на неё")
        self._watch_page(page)
        self.page = page
        asyncio.ensure_future(self._bring_front(page))

    @staticmethod
    async def _bring_front(page):
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=30000)
            await page.bring_to_front()
        except Exception:
            pass

    def _on_page_closed(self, page):
        if self.page is page:
            alive = [p for p in (self.context.pages if self.context else []) if not p.is_closed()]
            self.page = alive[-1] if alive else None

    async def get_page(self, wait=0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            async with self.lock:
                if self.page and not self.page.is_closed():
                    return self.page
                if self.context:
                    alive = [p for p in self.context.pages if not p.is_closed()]
                    if alive:
                        self.page = alive[-1]
                        return self.page
                    try:
                        self.page = await self.context.new_page()
                        return self.page
                    except Exception:
                        pass
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(1)

    async def _close_extra_tabs(self, keep):
        if not self.context:
            return
        for p in list(self.context.pages):
            if p is not keep and not p.is_closed():
                try:
                    await p.close()
                except Exception:
                    pass
        self.page = keep

    # ───────── Распознавание элементов (во всех фреймах) ─────────

    @staticmethod
    def _scopes(page):
        frames = [page.main_frame]
        for f in page.frames:
            if f is not page.main_frame and not f.is_detached():
                frames.append(f)
        return frames

    @staticmethod
    async def _first_visible(locator, need_enabled=False):
        try:
            for item in await locator.all():
                try:
                    if not await item.is_visible():
                        continue
                    if need_enabled and not await item.is_enabled():
                        continue
                    return item
                except Exception:
                    continue
        except Exception:
            pass
        return None

    async def _button_in(self, scope, pattern, need_enabled=False):
        for locator in (
            scope.get_by_role("button", name=pattern),
            scope.get_by_role("link", name=pattern),
            scope.locator("button, [role='button'], a, input[type='submit']").filter(has_text=pattern),
            scope.get_by_text(pattern),
        ):
            found = await self._first_visible(locator, need_enabled)
            if found:
                return found
        return None

    async def _button(self, page_or_scope, pattern, need_enabled=False):
        if hasattr(page_or_scope, "main_frame"):
            for scope in self._scopes(page_or_scope):
                found = await self._button_in(scope, pattern, need_enabled)
                if found:
                    return found
            return None
        return await self._button_in(page_or_scope, pattern, need_enabled)

    async def _page_text(self, page):
        parts = []
        for scope in self._scopes(page):
            try:
                parts.append(await scope.locator("body").inner_text(timeout=3000))
            except Exception:
                pass
        return "\n".join(parts)

    async def visible_buttons(self, page):
        texts = []
        for scope in self._scopes(page):
            try:
                texts.extend(await scope.evaluate(VISIBLE_BUTTONS_JS))
            except Exception:
                pass
        seen, result = set(), []
        for t in texts:
            if t not in seen:
                seen.add(t)
                result.append(t)
        return result[:25]

    @staticmethod
    async def _label(element, fallback="кнопка"):
        try:
            text = (await element.inner_text(timeout=2000)).strip()
            return re.sub(r"\s+", " ", text)[:40] or fallback
        except Exception:
            return fallback

    async def _click(self, element, label):
        """Кликает несколькими способами, пока один не сработает."""
        try:
            await element.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        try:
            await element.click(timeout=5000)
            return
        except Exception:
            log.info("Обычный клик по «%s» не прошёл, пробую force", label)
        try:
            await element.click(timeout=4000, force=True)
            return
        except Exception:
            log.info("Force-клик по «%s» не прошёл, кликаю мышью по координатам", label)
        try:
            box = await element.bounding_box()
            if box:
                await element.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                return
        except Exception:
            pass
        await element.evaluate("e => e.click()")

    async def _dismiss_popups(self, page):
        """Закрывает одно предупреждение. Возвращает текст кнопки или None."""
        for scope in self._scopes(page):
            try:
                dialogs = await scope.locator(DIALOG_SELECTOR).all()
            except Exception:
                continue
            for dialog in dialogs:
                try:
                    if not await dialog.is_visible():
                        continue
                except Exception:
                    continue
                await self._fill_name(dialog, BOT_NAME, strict=True)
                button = await self._button_in(dialog, DIALOG_DISMISS)
                if button:
                    label = await self._label(button)
                    await self._click(button, label)
                    log.info("Закрыто предупреждение: «%s»", label)
                    return label

        button = await self._button(page, SAFE_DISMISS)
        if button:
            label = await self._label(button)
            await self._click(button, label)
            log.info("Закрыто предупреждение: «%s»", label)
            return label
        return None

    async def _fill_name(self, scope, name, strict=False):
        """strict=True — только поле, явно подписанное как «имя»."""
        if not name:
            return False
        targets = self._scopes(scope) if hasattr(scope, "main_frame") else [scope]
        for target in targets:
            field = await self._first_visible(target.get_by_role("textbox", name=NAME_INPUT))
            if not field:
                field = await self._first_visible(target.get_by_placeholder(NAME_INPUT))
            if not field and not strict:
                field = await self._first_visible(
                    target.locator("input[type='text']:not([disabled]), input:not([type]):not([disabled])")
                )
            if not field:
                continue
            try:
                if (await field.input_value()).strip() != name:
                    await field.click(timeout=2000)
                    await field.fill("")
                    await field.type(name, delay=40)
                    log.info("Ввёл имя: %s", name)
                return True
            except Exception:
                pass
        return False

    async def _mute_before_join(self, page):
        for pattern, label in ((MIC_ON_BUTTON, "микрофон"), (CAM_ON_BUTTON, "камеру")):
            button = await self._button(page, pattern)
            if button:
                try:
                    await button.click(timeout=3000)
                    log.info("Выключил %s перед входом", label)
                except Exception:
                    pass

    async def _in_call(self, page):
        # Пока на экране есть «Подключиться» — это лобби, а не звонок
        if await self._button(page, JOIN_BUTTON):
            return False
        for scope in self._scopes(page):
            if await self._first_visible(scope.get_by_role("button", name=LEAVE_BUTTON)):
                return True
        return False

    async def _click_guest_name(self, page):
        """В лобби Телемоста имя «Гость» — кликабельный текст, по клику появляется поле ввода."""
        for scope in self._scopes(page):
            element = await self._first_visible(scope.get_by_text(re.compile(r"^\s*Гость\s*$")))
            if element:
                try:
                    await element.click(timeout=2000)
                    await asyncio.sleep(0.6)
                    return True
                except Exception:
                    pass
        return False

    async def detect_state(self, page=None):
        page = page or await self.get_page()
        if not page:
            return "no_browser"
        text = await self._page_text(page)
        if FATAL_TEXT.search(text):
            return "fatal"
        if await self._in_call(page):
            return "in_call"
        if WAITING_TEXT.search(text):
            return "waiting"
        if await self._button(page, JOIN_BUTTON):
            return "lobby"
        if await self._button(page, ENTRY_BUTTON):
            return "entry"
        return "unknown"

    # ───────── Умное подключение ─────────

    async def smart_join(self, url=None, name=None, timeout=JOIN_TIMEOUT, progress=None):
        target_url = url or WEBINAR_URL
        if not target_url or not target_url.startswith("https://"):
            return JoinResult(False, "bad_url", "Разрешены только HTTPS-ссылки.")
        name = name or BOT_NAME

        async with self.action_lock:
            page = await self.get_page(wait=60)
            if not page:
                return JoinResult(False, "no_browser", "Браузер не запустился.", critical=True)
            await self._close_extra_tabs(page)

            async def report(msg):
                log.info(msg)
                if progress:
                    try:
                        await progress(msg)
                    except Exception:
                        pass

            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=90000)
            except Exception as e:
                return JoinResult(False, "load_error", f"Страница не загрузилась: {str(e)[:200]}", critical=True)
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass

            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            dismissed, entries = [], []
            join_clicks = 0
            join_clicked_at = None
            entry_clicked = {}
            lobby_gone_ticks = 0
            in_call_ticks = 0
            name_clicked = False
            waiting_reported = False
            reloads = 0
            errors_in_row = 0
            last_progress = loop.time()
            last_url = page.url

            while loop.time() < deadline:
                page = await self.get_page(wait=10)
                if not page:
                    return JoinResult(False, "no_browser", "Вкладка закрылась.", critical=True)

                if page.url != last_url:
                    log.info("Страница сменилась: %s", page.url)
                    last_url = page.url
                    last_progress = loop.time()

                try:
                    await asyncio.wait_for(page.evaluate("1"), timeout=10)
                    errors_in_row = 0

                    await self._fill_name(page, name, strict=True)

                    label = await self._dismiss_popups(page)
                    if label:
                        dismissed.append(label)
                        last_progress = loop.time()
                        await asyncio.sleep(0.8)
                        continue

                    text = await self._page_text(page)
                    fatal = FATAL_TEXT.search(text)
                    if fatal:
                        return JoinResult(False, "fatal", f"Телемост пишет: «{fatal.group(0)}».")

                    if await self._in_call(page):
                        in_call_ticks += 1
                        if in_call_ticks >= 3 and join_clicks > 0:
                            return JoinResult(
                                True, "in_call", self._summary(dismissed, entries, join_clicks, "Я в звонке ✅")
                            )
                        if in_call_ticks >= 6:
                            return JoinResult(
                                True, "in_call", self._summary(dismissed, entries, join_clicks, "Я в звонке ✅")
                            )
                        await asyncio.sleep(1)
                        continue
                    in_call_ticks = 0

                    if WAITING_TEXT.search(text):
                        if not waiting_reported:
                            await report("⏳ Я в зале ожидания, жду когда впустят...")
                            waiting_reported = True
                            deadline = max(deadline, loop.time() + 15 * 60)
                        last_progress = loop.time()
                        await asyncio.sleep(3)
                        continue

                    join = await self._button(page, JOIN_BUTTON)
                    if join:
                        lobby_gone_ticks = 0
                        last_progress = loop.time()
                        if not name_clicked:
                            name_clicked = True
                            await self._click_guest_name(page)
                        await self._fill_name(page, name)
                        await self._mute_before_join(page)

                        if not await join.is_enabled():
                            await asyncio.sleep(1)
                            continue
                        if join_clicked_at and loop.time() - join_clicked_at < 4:
                            await asyncio.sleep(1)
                            continue

                        join_label = await self._label(join, "Подключиться")
                        await self._click(join, join_label)
                        join_clicks += 1
                        join_clicked_at = loop.time()
                        await report(f"👆 Нажал «{join_label}» (попытка {join_clicks})")
                        await asyncio.sleep(2.5)

                        if join_clicks >= 6 and reloads < 3:
                            reloads += 1
                            join_clicks = 0
                            await report("🔄 Кнопка не срабатывает, перезагружаю страницу")
                            await page.reload(wait_until="domcontentloaded", timeout=90000)
                        continue

                    entry = await self._button(page, ENTRY_BUTTON)
                    if entry:
                        label = await self._label(entry, "перейти")
                        key = (page.url, label)
                        if loop.time() - entry_clicked.get(key, 0) > 8:
                            entry_clicked[key] = loop.time()
                            await self._click(entry, label)
                            entries.append(label)
                            last_progress = loop.time()
                            await report(f"➡️ Нажал «{label}», иду дальше...")
                            await asyncio.sleep(3)
                            continue

                    if join_clicks:
                        lobby_gone_ticks += 1
                        if lobby_gone_ticks >= 4:
                            return JoinResult(
                                True,
                                "probably_in_call",
                                self._summary(
                                    dismissed, entries, join_clicks,
                                    "Экран входа исчез — скорее всего я в звонке ✅",
                                ),
                            )

                    if loop.time() - last_progress > 40 and reloads < 3:
                        buttons = await self.visible_buttons(page)
                        reloads += 1
                        last_progress = loop.time()
                        await report(
                            "🤔 Не вижу кнопки входа 40 сек. Вижу: "
                            + (", ".join(f"«{b}»" for b in buttons[:10]) or "ничего")
                            + "\n🔄 Перезагружаю страницу"
                        )
                        await page.reload(wait_until="domcontentloaded", timeout=90000)
                        continue

                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    errors_in_row += 1
                    log.warning("Ошибка в цикле подключения (%s подряд): %s", errors_in_row, e)
                    if errors_in_row >= 5:
                        return JoinResult(
                            False,
                            "crashed",
                            f"Страница зависла или упала: {str(e)[:200]}",
                            critical=True,
                        )

                await asyncio.sleep(1)

            page = await self.get_page()
            buttons = await self.visible_buttons(page) if page else []
            details = self._summary(dismissed, entries, join_clicks, "Не успел подключиться за отведённое время ⚠️")
            details += f"\nСтраница: {page.url if page else '—'}"
            details += "\nКнопки на экране: " + (", ".join(f"«{b}»" for b in buttons[:12]) or "нет")
            return JoinResult(False, "timeout", details, critical=True)

    async def _restart_and_wait(self, wait=60):
        async with self.lock:
            old = self.context
        await self.restart()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while loop.time() < deadline:
            async with self.lock:
                if (
                    self.context is not None
                    and self.context is not old
                    and self.page is not None
                    and not self.page.is_closed()
                ):
                    return True
            await asyncio.sleep(1)
        return False

    async def join_resilient(self, url=None, name=None, progress=None, attempts=JOIN_ATTEMPTS):
        """smart_join с автоперезапуском браузера при критических ошибках."""

        async def say(msg, stop_button=False):
            log.info(msg)
            if progress:
                try:
                    await progress(msg, stop_button=stop_button)
                except Exception:
                    pass

        self.joining = True
        try:
            result = None
            attempt = 0
            for attempt in range(1, attempts + 1):
                try:
                    result = await self.smart_join(url, name, progress=progress)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.exception("Критическая ошибка подключения")
                    result = JoinResult(False, "crashed", f"Критическая ошибка: {str(e)[:300]}", critical=True)

                if result.ok or not result.critical or attempt == attempts:
                    break

                reason = result.details.splitlines()[0] if result.details else result.state
                await say(
                    f"💥 Попытка {attempt}/{attempts} не удалась: {reason}\n"
                    "🔄 Перезапускаю браузер и пробую заново...",
                    stop_button=True,
                )
                if not await self._restart_and_wait():
                    await say("⚠️ Браузер долго не поднимается, пробую всё равно...")
                await asyncio.sleep(2)

            if not result.ok and result.critical:
                result.details += f"\nПопыток: {attempt}/{attempts}"
            return result
        finally:
            self.joining = False

    @staticmethod
    def _summary(dismissed, entries, join_clicks, headline):
        lines = [headline]
        if entries:
            lines.append(f"Переходы: {' → '.join(entries[:6])}")
        if dismissed:
            lines.append(f"Закрыл предупреждений: {len(dismissed)} ({', '.join(dismissed[:5])})")
        lines.append(f"Нажатий «Подключиться»: {join_clicks}")
        return "\n".join(lines)

    async def leave(self):
        page = await self.get_page()
        if not page:
            return "Браузер не запущен."
        try:
            button = await self._button(page, LEAVE_BUTTON)
            if button:
                await self._click(button, "Покинуть")
                await asyncio.sleep(1.5)
                confirm = await self._button(page, LEAVE_BUTTON)
                if confirm:
                    await self._click(confirm, "Покинуть")
            await self._close_extra_tabs(page)
            await page.goto("about:blank")
            return "🚪 Вышел из звонка."
        except Exception as e:
            return f"Ошибка выхода: {e}"

    async def status(self):
        page = await self.get_page()
        if not page:
            return "🔴 Chromium запускается или перезапускается."
        state_names = {
            "in_call": "🟢 в звонке",
            "waiting": "⏳ в зале ожидания",
            "lobby": "🚪 на экране входа",
            "entry": "➡️ на промежуточной странице",
            "fatal": "❌ встреча недоступна",
            "unknown": "❔ непонятно",
        }
        try:
            state = await self.detect_state(page)
            tabs = len([p for p in self.context.pages if not p.is_closed()]) if self.context else 0
            buttons = await self.visible_buttons(page)
            busy = "да" if self.busy else "нет"
            return (
                "🟢 Chromium работает\n"
                f"Состояние: {state_names.get(state, state)}\n"
                f"Сейчас подключаюсь: {busy}\n"
                f"Вкладок: {tabs}\n"
                f"Страница: {page.url}\n"
                f"Заголовок: {await page.title()}\n"
                "Кнопки: " + (", ".join(f"«{b}»" for b in buttons[:12]) or "нет")
            )
        except Exception as e:
            return f"Ошибка получения статуса: {e}"

    async def screenshot(self):
        page = await self.get_page()
        if not page:
            return None
        try:
            await page.bring_to_front()
        except Exception:
            pass
        return await page.screenshot(type="jpeg", quality=75)

    async def restart(self):
        async with self.lock:
            context = self.context
        if not context:
            return "Браузер уже запускается."
        try:
            await context.close()
            return "🔄 Браузер закрыт. Он запустится заново."
        except Exception as e:
            return f"Ошибка перезапуска: {e}"


# ───────────────────────────── Расписание ─────────────────────────────

REPEATS = {"once": "один раз", "daily": "каждый день", "weekly": "каждую неделю"}


class Schedule:
    def __init__(self, path):
        self.path = path
        self.items = []
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                self.items = json.load(f)
        except FileNotFoundError:
            self.items = []
        except Exception:
            log.exception("Не удалось прочитать расписание")
            self.items = []

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.items, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def add(self, url, start, duration, title, name, repeat):
        item = {
            "id": uuid.uuid4().hex[:6],
            "url": url,
            "start": start.isoformat(),
            "duration": duration,
            "title": title,
            "name": name,
            "repeat": repeat,
            "status": "planned",
            "reminded": False,
        }
        self.items.append(item)
        self.save()
        return item

    def get(self, item_id):
        return next((i for i in self.items if i["id"] == item_id), None)

    def remove(self, item_id):
        before = len(self.items)
        self.items = [i for i in self.items if i["id"] != item_id]
        self.save()
        return len(self.items) < before

    def upcoming(self):
        return sorted(
            (i for i in self.items if i["status"] in ("planned", "running")),
            key=lambda i: i["start"],
        )


def start_of(item):
    return datetime.fromisoformat(item["start"]).astimezone(TZ)


def fmt_dt(dt):
    return dt.astimezone(TZ).strftime("%d.%m %H:%M")


def parse_when(text, now):
    t = text.strip().lower().replace(",", " ")
    t = re.sub(r"\s+", " ", t)

    m = re.fullmatch(r"(сегодня|завтра|послезавтра)?\s*(\d{1,2})[:.](\d{2})", t)
    if m:
        offset = {"сегодня": 0, "завтра": 1, "послезавтра": 2}.get(m.group(1) or "", 0)
        hour, minute = int(m.group(2)), int(m.group(3))
        if hour > 23 or minute > 59:
            return None
        dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=offset)
        if not m.group(1) and dt <= now:
            dt += timedelta(days=1)
        return dt

    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))? (\d{1,2})[:.](\d{2})", t)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now.year
        if year < 100:
            year += 2000
        try:
            dt = datetime(year, month, day, int(m.group(4)), int(m.group(5)), tzinfo=TZ)
        except ValueError:
            return None
        if not m.group(3) and dt < now - timedelta(days=1):
            dt = dt.replace(year=year + 1)
        return dt
    return None


class Scheduler:
    def __init__(self, browser, schedule, notify, notify_photo):
        self.browser = browser
        self.schedule = schedule
        self.notify = notify
        self.notify_photo = notify_photo
        self.session_task = None
        self.session_item_id = None
        self.stopping = asyncio.Event()

    async def run(self):
        while not self.stopping.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("Ошибка планировщика")
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass

    async def tick(self):
        now = datetime.now(TZ)
        for item in list(self.schedule.items):
            if item["status"] != "planned":
                continue
            start = start_of(item)
            end = start + timedelta(minutes=item["duration"])

            if now >= end:
                item["status"] = "missed"
                self.schedule.save()
                self._schedule_next(item)
                await self.notify(f"😴 Пропущен вебинар «{item['title']}» ({fmt_dt(start)}) — бот был выключен.")
                continue

            if not item.get("reminded") and now >= start - timedelta(minutes=REMIND_BEFORE_MIN):
                item["reminded"] = True
                self.schedule.save()
                await self.notify(
                    f"⏰ Через {max(0, int((start - now).total_seconds() // 60))} мин "
                    f"вебинар «{item['title']}». Подключусь сам."
                )

            if now >= start - timedelta(minutes=JOIN_EARLY_MIN):
                await self.start_session(item)

    async def start_session(self, item):
        if self.session_task and not self.session_task.done():
            prev = self.schedule.get(self.session_item_id)
            await self.notify(
                f"🔀 Начинается «{item['title']}», выхожу из «{prev['title'] if prev else 'предыдущего'}»."
            )
            self.session_task.cancel()
            try:
                await self.session_task
            except (asyncio.CancelledError, Exception):
                pass

        item["status"] = "running"
        self.schedule.save()
        self.session_item_id = item["id"]
        self.session_task = asyncio.create_task(self.run_session(item))

    async def _progress(self, text, stop_button=False):
        await self.notify(text, markup=STOP_MARKUP if stop_button else None)

    async def stop_session(self):
        if self.session_task and not self.session_task.done():
            self.session_task.cancel()
            try:
                await self.session_task
            except (asyncio.CancelledError, Exception):
                pass
            return True
        return False

    async def run_session(self, item):
        title = item["title"]
        end = start_of(item) + timedelta(minutes=item["duration"])
        rejoins = 0
        try:
            await self.notify(f"🚀 Подключаюсь к «{title}»...", markup=STOP_MARKUP)
            result = await self.browser.join_resilient(item["url"], item.get("name"), progress=self._progress)
            await self.notify(result.details)
            await self.send_screenshot(f"📸 «{title}»")

            if result.state == "fatal":
                item["status"] = "failed"
                return

            unknown_ticks = 0
            while datetime.now(TZ) < end:
                await asyncio.sleep(WATCH_INTERVAL)
                state = await self.browser.detect_state()

                if state == "fatal":
                    await self.notify(f"🏁 «{title}»: встреча закончилась раньше.")
                    break
                if state in ("in_call", "waiting"):
                    unknown_ticks = 0
                    continue
                if state == "unknown":
                    unknown_ticks += 1
                    if unknown_ticks < 4:
                        continue

                rejoins += 1
                unknown_ticks = 0
                await self.notify(f"⚠️ Похоже, меня выкинуло из «{title}». Переподключаюсь (#{rejoins})...")
                result = await self.browser.join_resilient(item["url"], item.get("name"), progress=self._progress)
                await self.notify(result.details)
                if result.state == "fatal":
                    break

            item["status"] = "done"
            await self.notify(await self.browser.leave())
            await self.notify(f"✅ Вебинар «{title}» завершён. Переподключений: {rejoins}.")

        except asyncio.CancelledError:
            item["status"] = "cancelled"
            try:
                await self.browser.leave()
            except Exception:
                pass
            raise
        except Exception as e:
            log.exception("Ошибка сессии")
            item["status"] = "failed"
            await self.notify(f"❌ Ошибка во время «{title}»: {str(e)[:500]}")
        finally:
            self.schedule.save()
            self._schedule_next(item)
            if self.session_item_id == item["id"]:
                self.session_item_id = None

    def _schedule_next(self, item):
        step = {"daily": timedelta(days=1), "weekly": timedelta(weeks=1)}.get(item.get("repeat"))
        if not step:
            return
        nxt = start_of(item) + step
        now = datetime.now(TZ)
        while nxt + timedelta(minutes=item["duration"]) <= now:
            nxt += step
        self.schedule.add(item["url"], nxt, item["duration"], item["title"], item.get("name"), item["repeat"])
        item["repeat"] = "once"
        self.schedule.save()

    async def send_screenshot(self, caption):
        try:
            photo = await self.browser.screenshot()
            if photo:
                await self.notify_photo(photo, caption)
        except Exception:
            log.exception("Не удалось отправить скриншот")


# ───────────────────────────── Telegram ─────────────────────────────

BTN_STATUS = "📊 Статус"
BTN_JOIN = "🌐 Подключиться сейчас"
BTN_SHOT = "📸 Скриншот"
BTN_RESTART = "🔄 Перезапустить браузер"
BTN_ADD = "➕ Добавить вебинар"
BTN_LIST = "📅 Расписание"
BTN_LEAVE = "🚪 Выйти из звонка"
BTN_CANCEL = "❌ Отмена"
BTN_STOP = "⛔ Прекратить подключение"

STOP_MARKUP = InlineKeyboardMarkup(
    [[InlineKeyboardButton("⛔ Прекратить попытку подключения", callback_data="stopjoin")]]
)

KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_ADD, BTN_LIST],
        [BTN_JOIN, BTN_STOP],
        [BTN_STATUS, BTN_SHOT],
        [BTN_LEAVE, BTN_RESTART],
    ],
    resize_keyboard=True,
)
CANCEL_KEYBOARD = ReplyKeyboardMarkup([[BTN_CANCEL]], resize_keyboard=True)
DURATION_KEYBOARD = ReplyKeyboardMarkup([["45", "60", "90", "120"], [BTN_CANCEL]], resize_keyboard=True)
REPEAT_KEYBOARD = ReplyKeyboardMarkup(
    [["Один раз", "Каждый день", "Каждую неделю"], [BTN_CANCEL]], resize_keyboard=True
)
SKIP_KEYBOARD = ReplyKeyboardMarkup([["Пропустить"], [BTN_CANCEL]], resize_keyboard=True)

HELP_TEXT = (
    "🤖 Webinar Helper\n\n"
    "• ➕ Добавить вебинар — пошагово запишу встречу в расписание\n"
    "• Быстро: /add ССЫЛКА 25.11 19:00 90\n"
    "• 📅 Расписание — список и удаление\n"
    "• 🌐 Подключиться сейчас — или просто пришли ссылку\n\n"
    "Сам закрываю окна «Понятно», ввожу имя, выключаю микро/камеру, "
    "жму «Подключиться», жду в зале ожидания и переподключаюсь, если выкинет.\n"
    "Если случилась критическая ошибка — перезапущу браузер и попробую снова (до 3 раз).\n"
    "⛔ Прекратить подключение — остановит попытки в любой момент."
)


def schedule_text(schedule):
    items = schedule.upcoming()
    if not items:
        return "📭 Расписание пустое. Нажми «➕ Добавить вебинар».", None
    lines = ["📅 Ближайшие вебинары:\n"]
    buttons = []
    for i in items:
        start = start_of(i)
        mark = "🟢 идёт" if i["status"] == "running" else "🕒"
        repeat = "" if i["repeat"] == "once" else f" 🔁 {REPEATS[i['repeat']]}"
        lines.append(f"{mark} {fmt_dt(start)} — «{i['title']}» ({i['duration']} мин){repeat}")
        buttons.append([InlineKeyboardButton(f"🗑 {fmt_dt(start)} {i['title'][:25]}", callback_data=f"del:{i['id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def main():
    os.makedirs(PROFILE_DIR, exist_ok=True)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    async with async_playwright() as playwright:
        browser = Browser(playwright)
        browser_task = asyncio.create_task(browser.run())
        schedule = Schedule(SCHEDULE_FILE)
        app = None
        scheduler = None
        scheduler_task = None

        if token and chat_id:
            try:
                allowed_chat_id = int(chat_id)
                app = Application.builder().token(token).concurrent_updates(True).build()

                async def notify(text, markup=None):
                    try:
                        await app.bot.send_message(allowed_chat_id, text, reply_markup=markup)
                    except Exception:
                        log.exception("Не удалось отправить сообщение")

                async def notify_photo(photo, caption):
                    await app.bot.send_photo(allowed_chat_id, photo=photo, caption=caption)

                scheduler = Scheduler(browser, schedule, notify, notify_photo)

                def allowed(update):
                    return update.effective_chat is not None and update.effective_chat.id == allowed_chat_id

                async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
                    if not allowed(update):
                        return
                    context.user_data.pop("add", None)
                    await update.message.reply_text(HELP_TEXT, reply_markup=KEYBOARD)

                manual = {"task": None}

                async def run_manual_join(update, url):
                    async def progress(msg, stop_button=False):
                        await update.message.reply_text(msg, reply_markup=STOP_MARKUP if stop_button else None)

                    try:
                        result = await browser.join_resilient(url, progress=progress)
                        await update.message.reply_text(result.details)
                        photo = await browser.screenshot()
                        if photo:
                            await update.message.reply_photo(photo=photo, caption="📸 Экран Chromium")
                    except asyncio.CancelledError:
                        await update.message.reply_text("⏹ Подключение остановлено.")
                        raise
                    except Exception as e:
                        log.exception("Ошибка ручного подключения")
                        await update.message.reply_text(f"❌ Ошибка подключения: {str(e)[:400]}")

                async def join_now(update, url=None):
                    if browser.busy:
                        await update.message.reply_text(
                            "⏳ Я уже подключаюсь. Нажми «📊 Статус» чтобы посмотреть, что вижу, "
                            "или остановить кнопкой ниже.",
                            reply_markup=STOP_MARKUP,
                        )
                        return
                    await update.message.reply_text(
                        "⏳ Подключаюсь, буду писать что делаю...", reply_markup=STOP_MARKUP
                    )
                    manual["task"] = asyncio.create_task(run_manual_join(update, url))

                async def stop_manual():
                    task = manual["task"]
                    if task and not task.done():
                        task.cancel()
                        try:
                            await task
                        except (asyncio.CancelledError, Exception):
                            pass
                        return True
                    return False

                async def stop_connecting():
                    stopped_manual = await stop_manual()
                    stopped_scheduled = await scheduler.stop_session()
                    if stopped_manual or stopped_scheduled:
                        await browser.leave()
                        return "⛔ Прекратил попытку подключения. Браузер свободен."
                    return "Сейчас я ни к чему не подключаюсь. Если я в звонке — нажми «🚪 Выйти из звонка»."

                async def quick_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
                    if not allowed(update):
                        return
                    args = context.args
                    if len(args) < 3 or not args[0].startswith("https://"):
                        await update.message.reply_text(
                            "Формат: /add ССЫЛКА 25.11 19:00 [минуты]\n"
                            "или: /add ССЫЛКА завтра 19:00 [минуты]"
                        )
                        return
                    when = parse_when(f"{args[1]} {args[2]}", datetime.now(TZ))
                    if not when:
                        await update.message.reply_text("Не понял дату/время 🤔")
                        return
                    duration = int(args[3]) if len(args) > 3 and args[3].isdigit() else DEFAULT_DURATION
                    item = schedule.add(args[0], when, duration, f"Вебинар {fmt_dt(when)}", BOT_NAME, "once")
                    await update.message.reply_text(
                        f"✅ Записал: {fmt_dt(when)}, {duration} мин (id {item['id']})",
                        reply_markup=KEYBOARD,
                    )

                async def handle_add_step(update, context, message):
                    draft = context.user_data["add"]
                    step = draft["step"]

                    if step == "url":
                        if not message.startswith("https://"):
                            await update.message.reply_text("Нужна ссылка, начинающаяся с https://")
                            return
                        draft["url"] = message
                        draft["step"] = "when"
                        await update.message.reply_text(
                            "🕒 Когда? Примеры:\n• 25.11 19:00\n• завтра 18:30\n• 19:00 (ближайшее)",
                            reply_markup=CANCEL_KEYBOARD,
                        )

                    elif step == "when":
                        when = parse_when(message, datetime.now(TZ))
                        if not when:
                            await update.message.reply_text("Не понял 🤔 Напиши как «25.11 19:00» или «завтра 18:30»")
                            return
                        if when < datetime.now(TZ) - timedelta(minutes=5):
                            await update.message.reply_text("Это время уже прошло. Укажи будущее.")
                            return
                        draft["when"] = when.isoformat()
                        draft["step"] = "duration"
                        await update.message.reply_text("⏱ Сколько минут длится?", reply_markup=DURATION_KEYBOARD)

                    elif step == "duration":
                        if not message.isdigit() or not 5 <= int(message) <= 600:
                            await update.message.reply_text("Число минут от 5 до 600")
                            return
                        draft["duration"] = int(message)
                        draft["step"] = "title"
                        await update.message.reply_text("📝 Как назвать вебинар?", reply_markup=SKIP_KEYBOARD)

                    elif step == "title":
                        when = datetime.fromisoformat(draft["when"])
                        draft["title"] = f"Вебинар {fmt_dt(when)}" if message == "Пропустить" else message[:60]
                        draft["step"] = "name"
                        await update.message.reply_text(
                            "👤 Под каким именем заходить? (если Телемост спросит)",
                            reply_markup=SKIP_KEYBOARD,
                        )

                    elif step == "name":
                        draft["name"] = BOT_NAME if message == "Пропустить" else message[:40]
                        draft["step"] = "repeat"
                        await update.message.reply_text("🔁 Повторять?", reply_markup=REPEAT_KEYBOARD)

                    elif step == "repeat":
                        repeat = {"один раз": "once", "каждый день": "daily", "каждую неделю": "weekly"}.get(
                            message.lower()
                        )
                        if not repeat:
                            await update.message.reply_text("Выбери кнопкой 👇", reply_markup=REPEAT_KEYBOARD)
                            return
                        when = datetime.fromisoformat(draft["when"])
                        item = schedule.add(draft["url"], when, draft["duration"], draft["title"], draft["name"], repeat)
                        context.user_data.pop("add", None)
                        await update.message.reply_text(
                            "✅ Записал!\n"
                            f"«{item['title']}»\n"
                            f"🕒 {fmt_dt(when)} · {item['duration']} мин · {REPEATS[repeat]}\n"
                            f"Подключусь за {JOIN_EARLY_MIN} мин до начала, напомню за {REMIND_BEFORE_MIN}.",
                            reply_markup=KEYBOARD,
                        )

                async def commands(update: Update, context: ContextTypes.DEFAULT_TYPE):
                    if not allowed(update):
                        log.warning("Отклонено сообщение от постороннего чата")
                        return
                    message = update.message.text.strip()

                    if message == BTN_CANCEL:
                        context.user_data.pop("add", None)
                        await update.message.reply_text("Отменил.", reply_markup=KEYBOARD)
                        return

                    if "add" in context.user_data:
                        await handle_add_step(update, context, message)
                        return

                    if message == BTN_ADD:
                        context.user_data["add"] = {"step": "url"}
                        await update.message.reply_text("🔗 Пришли ссылку на вебинар", reply_markup=CANCEL_KEYBOARD)
                    elif message == BTN_LIST:
                        text, markup = schedule_text(schedule)
                        await update.message.reply_text(text, reply_markup=markup)
                    elif message == BTN_STATUS:
                        await update.message.reply_text(await browser.status())
                    elif message == BTN_JOIN:
                        if not WEBINAR_URL:
                            await update.message.reply_text("Пришли ссылку на вебинар — подключусь.")
                        else:
                            await join_now(update)
                    elif message == BTN_STOP:
                        await update.message.reply_text(await stop_connecting(), reply_markup=KEYBOARD)
                    elif message == BTN_LEAVE:
                        stopped_manual = await stop_manual()
                        if not await scheduler.stop_session() and not stopped_manual:
                            await update.message.reply_text(await browser.leave())
                        else:
                            await update.message.reply_text("🚪 Остановил текущий вебинар и вышел.")
                    elif message == BTN_SHOT:
                        try:
                            photo = await browser.screenshot()
                            if photo:
                                await update.message.reply_photo(photo=photo, caption="📸 Экран Chromium")
                            else:
                                await update.message.reply_text("Браузер пока запускается.")
                        except Exception as e:
                            await update.message.reply_text(f"Ошибка скриншота: {e}")
                    elif message == BTN_RESTART:
                        await update.message.reply_text(await browser.restart())
                    elif message.startswith("https://"):
                        await join_now(update, message)
                    else:
                        await update.message.reply_text(HELP_TEXT, reply_markup=KEYBOARD)

                async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
                    query = update.callback_query
                    if not allowed(update):
                        await query.answer()
                        return
                    data = query.data or ""
                    if data == "stopjoin":
                        await query.answer("Останавливаю...")
                        try:
                            await query.edit_message_reply_markup(reply_markup=None)
                        except Exception:
                            pass
                        await query.message.reply_text(await stop_connecting(), reply_markup=KEYBOARD)
                        return
                    if data.startswith("del:"):
                        item_id = data[4:]
                        if scheduler.session_item_id == item_id:
                            await scheduler.stop_session()
                        removed = schedule.remove(item_id)
                        await query.answer("Удалено" if removed else "Уже нет")
                        text, markup = schedule_text(schedule)
                        await query.edit_message_text(text, reply_markup=markup)

                app.add_handler(CommandHandler(["start", "help"], start))
                app.add_handler(CommandHandler("add", quick_add))
                app.add_handler(CallbackQueryHandler(on_callback))
                app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, commands))

                await app.initialize()
                await app.start()
                await app.updater.start_polling(drop_pending_updates=True)
                log.info("Telegram-бот запущен.")

                for item in schedule.items:
                    if item["status"] == "running":
                        item["status"] = "planned"
                schedule.save()
                scheduler_task = asyncio.create_task(scheduler.run())

            except Exception:
                log.exception("Не удалось запустить Telegram-бота.")
                if app:
                    try:
                        if app.updater and app.updater.running:
                            await app.updater.stop()
                        if app.running:
                            await app.stop()
                        await app.shutdown()
                    except Exception:
                        pass
                app = None
        else:
            log.warning("Telegram отключён. Добавь TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в Railway Variables.")

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop_event.set)

        try:
            await stop_event.wait()
        finally:
            if scheduler:
                scheduler.stopping.set()
                await scheduler.stop_session()
            if scheduler_task:
                await scheduler_task

            browser.stopping.set()
            async with browser.lock:
                context = browser.context
            if context:
                try:
                    await context.close()
                except Exception:
                    pass

            if app:
                if app.updater and app.updater.running:
                    await app.updater.stop()
                if app.running:
                    await app.stop()
                await app.shutdown()

            await browser_task


if __name__ == "__main__":
    asyncio.run(main())