"""
Chat management module for WhatsApp Web automation.

This module provides comprehensive chat management functionality including
opening chats, searching conversations, sending messages and files, and
detecting unread chats.
"""

import asyncio
import inspect
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from .logging_setup import get_logger

logger = get_logger(__name__)

from playwright.async_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)

from .constants import locator as loc
from .object.message import (
    DirectionSignal,
    FileMessage,
    Message,
    VoiceMessage,
    _bare_msg_id,
    _flag_direction_fallback,
    _model_bubbles,
    _safe_dispose,
)
from .codec_detector import detect_codec
from .wa_elements import filter_is_selected, parse_composer_label, same_chat

# Constants
DEFAULT_DOWNLOADS_DIR = Path.home() / "Downloads" / "WhatsAppFiles"
UNREAD_ARIA_PATTERN = r"(?:mensaje(?:s)?\s+no\s+le[ií]do[s]?|unread)"
MIN_VISIBLE_CHATS_THRESHOLD = 2
DEFAULT_WAIT_TIMEOUT = 30000

# Character the Lexical composer's inner_text shows in place of one character
# before a "\n* " list line (observed live 2026-10-20 on every real bot reply
# with lists; the message itself is sent intact).
_COMPOSER_RENDER_ARTIFACT = "•"


def composer_holds(typed: str, message: str) -> bool:
    """Whether the composer text read back is `message`.

    Same length, and any differing character is the editor's render artifact.
    Stray keystrokes change the length, so they are still caught.
    """
    if len(typed) != len(message):
        return False
    return all(t == m or t == _COMPOSER_RENDER_ARTIFACT for t, m in zip(typed, message))


class ChatManager:
    """
    Manages chat operations for WhatsApp Web.

    This class handles all chat-related operations including:
    - Opening and closing chats
    - Searching for conversations
    - Sending messages and files
    - Detecting unread chats
    - Downloading files from chats
    - Managing group operations

    Attributes:
        client: Reference to the main WhatsApp client
        _page: Playwright page object for browser interactions
        wa_elements: WhatsApp Web elements helper
    """

    def __init__(self, client: "Client") -> None:
        """
        Initialize ChatManager with client reference.

        Args:
            client: The main WhatsApp client instance
        """
        self.client = client
        self._page = client._page
        self.wa_elements = client.wa_elements

    async def _reset_chat_list(self) -> None:
        """
        Show the "All" filter scrolled to the top before a scan.

        The chat list is virtualized: only rendered rows can be swept, and new
        activity lands at the top. If the list was left on another filter or
        scrolled down (e.g. after opening an older chat), unread chats stay
        invisible until something scrolls it back.
        """
        try:
            tab = self._page.locator(loc.ALL_CHATS_BUTTON).first
            if await tab.count() and not await filter_is_selected(tab):
                await tab.click()
        except Exception as e:
            logger.debug(f"Could not select the 'All' filter: {e}")
        try:
            await self._page.evaluate(
                """() => {
                    const pane = document.querySelector('#pane-side');
                    if (pane) pane.scrollTop = 0;
                }"""
            )
            await self._page.wait_for_timeout(300)  # let the top rows render
        except Exception as e:
            logger.debug(f"Could not scroll the chat list to the top: {e}")

    async def _check_unread_chats(self, debug: bool = True) -> List[Dict[str, Any]]:
        """
        Detect all unread chats in the sidebar.

        This method scans the chat list to identify unread messages using multiple
        heuristics including aria-labels, badges, and font weight detection.

        Args:
            debug: If True, prints debug information during execution

        Returns:
            List of dictionaries containing unread chat information

        Note:
            The method uses multiple detection strategies:
            1. aria-label matching for 'unread' or 'mensaje(s) no leído'
            2. Explicit unread badge detection
            3. Bold font weight detection on chat titles
        """
        unread_chats: List[Dict[str, Any]] = []
        _scan_start = time.monotonic()
        async with self.client._page_lock:
            await self.close()  # Ensure no chat is currently open

            def log(msg: str, level: int = logging.DEBUG) -> None:
                """Loguea el detalle del escaneo vía logging.

                Antes era un print() gateado por `debug=True` (default), lo que
                generaba ~217k líneas/día de ruido en el consumidor. Ahora el
                nivel del logger decide: silencioso por defecto, visible con
                ``logging.getLogger('whatsplay.chat_manager').setLevel(DEBUG)``.
                """
                if debug:
                    logger.log(level, msg)

            async def _wait_for_grid() -> None:
                """Wait for the chat grid to be present and hydrated."""
                try:
                    await self._page.locator(loc.CHAT_LIST_GRID).wait_for(timeout=30000)
                except Exception:
                    # Retry once more after a longer pause (WhatsApp Web may still be loading)
                    log("DEBUG: Grid not found on first wait, retrying...")
                    await self._page.wait_for_timeout(3000)
                    try:
                        await self._page.locator(loc.CHAT_LIST_GRID).wait_for(timeout=30000)
                    except Exception:
                        log("DEBUG: Grid still not found after retry")

            async def _get_scroller_handle():
                """
                Resolve the scrolling container to confirm the virtualized list
                is mounted. The handle is not needed by the caller, so every
                handle created here is released before returning. This runs on
                every scan tick (~every poll_freq): undisposed handles pin DOM
                nodes in the renderer until it cannot commit heap and crashes.
                """
                grid = self._page.locator(loc.CHAT_LIST_GRID)
                grid_h = await grid.element_handle()

                if not grid_h:
                    await _safe_dispose(
                        await self._page.locator("#pane-side").element_handle()
                    )
                    return

                try:
                    await _safe_dispose(await grid_h.evaluate_handle(
                        """(el) => {
                            let cur = el;
                            while (cur && cur !== document.body) {
                                const s = getComputedStyle(cur);
                                if ((s.overflowY === 'auto' || s.overflowY === 'scroll') &&
                                    cur.clientHeight < cur.scrollHeight) return cur;
                                cur = cur.parentElement;
                            }
                            return document.querySelector('#pane-side');
                        }"""
                    ))
                finally:
                    await _safe_dispose(grid_h)

            async def _is_row_unread(row_loc) -> bool:
                """
                Determine if a chat row represents an unread conversation.

                Uses multiple detection strategies:
                1. aria-label with 'unread' or 'mensaje(s) no leído'
                2. Explicit unread badge
                3. Bold font weight on title (>= 600)

                Args:
                    row_loc: Locator for the chat row

                Returns:
                    True if the chat is unread, False otherwise
                """
                try:
                    # Strategy 1: Check aria-label for unread indicators
                    has_aria = await row_loc.locator("[aria-label]").evaluate_all(
                        "(els, rx) => els.some(el => (el.getAttribute('aria-label')||'').match(new RegExp(rx,'i')))",
                        UNREAD_ARIA_PATTERN,
                    )
                    if has_aria:
                        return True

                    # Strategy 2: Check for explicit unread badge
                    try:
                        if await row_loc.locator(f"xpath={loc.UNREAD_BADGE}").count() > 0:
                            return True
                    except Exception:
                        pass

                    # Strategy 3: Check for bold font weight on title
                    title = row_loc.locator(f"xpath={loc.SPAN_TITLE}")
                    if await title.count() == 0:
                        return False

                    is_bold = await title.evaluate(
                        """(el) => {
                            const w = getComputedStyle(el).fontWeight;
                            const n = parseInt(w, 10);
                            return isNaN(n) ? /bold/i.test(w) : n >= 600;
                        }"""
                    )
                    # Strategy 4: Check for inline "X mensaje(s) no leido(s)" text in title
                    try:
                        if await row_loc.locator(f"xpath={loc.UNREAD_BADGE_TEXT}").count() > 0:
                            return True
                    except Exception:
                        pass

                    return bool(is_bold)

                except Exception:
                    return False

            async def _parse_row(row_loc):
                """
                Parse a chat row into structured data.

                Args:
                    row_loc: Locator for the chat row

                Returns:
                    Dictionary with chat information or None if parsing fails
                """
                handle = await row_loc.element_handle()
                if not handle:
                    return None
                try:
                    return await self._parse_search_result(handle, "CHATS")
                finally:
                    # The parsed dict carries plain data only; release the row
                    # handle so it does not pin the node across scan ticks.
                    await _safe_dispose(handle)

            try:
                # Step 0: Wait for UI to be ready
                await _wait_for_grid()
                await self._reset_chat_list()

                # Step 1: Debug initial state
                try:
                    total_rows_now = await self._page.locator(f"xpath={loc.CHAT_LIST_ROWS}").count()
                    log(f"DEBUG: Initially visible rows: {total_rows_now}")

                    if total_rows_now <= MIN_VISIBLE_CHATS_THRESHOLD:
                        tab = self._page.locator(loc.ALL_CHATS_BUTTON).first
                        if not await tab.count():
                            log("DEBUG: Few chats visible, 'All' filter not found")
                        elif await filter_is_selected(tab):
                            log("DEBUG: Few chats visible, 'All' already selected")
                        else:
                            await tab.click()  # a pressed toggle would un-press
                            log("DEBUG: Few chats visible, clicked 'All'")

                except Exception as e:
                    log(f"DEBUG: Few-rows check failed: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}")

                # Step 2: Get correct scroller for virtualized list
                await _get_scroller_handle()

                # Step 3: Sweep visible rows
                async def sweep(tag: str) -> None:
                    """
                    Scan visible chat rows for unread messages.

                    Args:
                        tag: Label for this sweep operation (for debugging)
                    """
                    nonlocal unread_chats
                    rows = self._page.locator(f"xpath={loc.CHAT_LIST_ROWS}")
                    count = await rows.count()
                    log(f"DEBUG: {tag}: Currently visible rows: {count}")

                    for i in range(count):
                        row = rows.nth(i)
                        try:
                            if await _is_row_unread(row):
                                chat = await _parse_row(row)
                                if chat:
                                    unread_chats.append(chat)
                                    log(f"✓ Unread ({tag}): {chat.get('name', 'No name')}")
                        except Exception as e:
                            log(f"DEBUG: Error evaluating row {i} ({tag}): {e}")

                # Step 4: Initial sweep
                await sweep("initial")

                # Step 5: Deduplication
                def _get_chat_key(ch: Dict[str, Any]) -> tuple:
                    """Generate a unique key for a chat to enable deduplication."""
                    return ch.get("id") or (
                        ch.get("name"),
                        ch.get("last_message"),
                        ch.get("last_activity"),
                    )

                seen = set()
                dedup = []
                for ch in unread_chats:
                    k = _get_chat_key(ch)
                    if k in seen:
                        continue
                    seen.add(k)
                    dedup.append(ch)
                unread_chats = dedup

            except Exception as e:
                await self.client.emit("on_warning", f"Error detecting unread chats: {e}")
                log(f"DEBUG: General error: {e}")

        # Step 6: Final summary
        # Una sola línea a INFO con el resultado del escaneo (útil y barata),
        # y el detalle por chat a DEBUG. Antes eran 5 líneas por ciclo ×43k
        # ciclos/día; ahora una línea por ciclo, y el detalle on-demand.
        logger.info(
            "unread_scan: found=%d duration_ms=%.0f",
            len(unread_chats),
            (time.monotonic() - _scan_start) * 1000,
        )
        if logger.isEnabledFor(logging.DEBUG):
            for i, chat in enumerate(unread_chats, 1):
                logger.debug("  unread %d. %s", i, chat.get("name", "No name"))

        return unread_chats

    async def _parse_search_result(self, element, result_type: str = "CHATS") -> Optional[Dict[str, Any]]:
        """
        Parse a search result element into structured data.

        Args:
            element: ElementHandle of the search result row
            result_type: Type of result (default: "CHATS")

        Returns:
            Dictionary containing parsed chat information or None if parsing fails

        Note:
            Handles two main layouts:
            - 3 components: Group chats (group name, title, last message)
            - 2 components: Direct chats (title, last message)

            Every ElementHandle created here is released in the finally block.
            This runs on every scan tick, and undisposed handles pin DOM nodes
            in the renderer until it cannot commit heap and crashes (SIGTRAP).
        """
        components: list = []
        unread_el = mic_span = span_title_0 = span_title_1 = None
        datetime_children: list = []
        info_children: list = []
        try:
            components = await element.query_selector_all(
                "xpath=.//div[@role='gridcell' and @aria-colindex='2']/parent::div/div"
            )
            count = len(components)

            # Extract unread count
            unread_el = await element.query_selector(f"xpath={loc.SEARCH_ITEM_UNREAD_MESSAGES}")
            unread_count = await unread_el.inner_text() if unread_el else "0"

            # Check for audio message
            mic_span = await components[1].query_selector(loc.CHAT_LIST_VOICE_ICON)

            if count == 3:
                # Group chat layout
                span_title_0 = await components[0].query_selector(f"xpath={loc.SPAN_TITLE}")
                group_title = await span_title_0.get_attribute("title") if span_title_0 else ""

                datetime_children = await components[0].query_selector_all("xpath=./*")
                datetime_text = await datetime_children[1].text_content() if len(datetime_children) > 1 else ""

                span_title_1 = await components[1].query_selector(f"xpath={loc.SPAN_TITLE}")
                title = await span_title_1.get_attribute("title") if span_title_1 else ""

                info_text = (await components[2].text_content()) or ""
                info_text = info_text.replace("\n", "")

                # Skip invalid states
                if any(x in info_text for x in ["loading", "status-", "typing"]):
                    return None

                return {
                    "type": result_type,
                    "group": group_title,
                    "name": title,
                    "last_activity": datetime_text,
                    "last_message": info_text,
                    "last_message_type": "audio" if mic_span else "text",
                    "unread_count": unread_count,
                }

            elif count == 2:
                # Direct chat layout
                span_title_0 = await components[0].query_selector(f"xpath={loc.SPAN_TITLE}")
                title = await span_title_0.get_attribute("title") if span_title_0 else ""

                datetime_children = await components[0].query_selector_all("xpath=./*")
                datetime_text = await datetime_children[1].text_content() if len(datetime_children) > 1 else ""

                info_children = await components[1].query_selector_all("xpath=./*")
                info_text = (await info_children[0].text_content() if len(info_children) > 0 else "") or ""
                info_text = info_text.replace("\n", "")

                # Skip invalid states
                if any(x in info_text for x in ["loading", "status-", "typing"]):
                    return None

                return {
                    "type": result_type,
                    "name": title,
                    "last_activity": datetime_text,
                    "last_message": info_text,
                    "last_message_type": "audio" if mic_span else "text",
                    "unread_count": unread_count,
                    "group": None,
                }

            return None

        except Exception as e:
            logger.warning(f"Error parsing result: {e}")
            return None
        finally:
            for _h in components:
                await _safe_dispose(_h)
            await _safe_dispose(unread_el)
            await _safe_dispose(mic_span)
            await _safe_dispose(span_title_0)
            await _safe_dispose(span_title_1)
            for _h in datetime_children:
                await _safe_dispose(_h)
            for _h in info_children:
                await _safe_dispose(_h)

    async def close(self) -> None:
        """
        Close an active search first, otherwise close the current chat.

        Search owns its Escape event so it cannot bubble through and close
        the underlying chat in the same operation.
        """
        if self._page:
            try:
                close_search = getattr(self.wa_elements, "close_search", None)
                if close_search:
                    try:
                        result = close_search()
                        if inspect.isawaitable(result):
                            if await result:
                                return
                        elif result is True:
                            return
                    except Exception as e:
                        await self.client.emit("on_warning", f"Error trying to close search: {e}")
                await self._page.keyboard.press("Escape")
                await asyncio.sleep(0.5)  # Allow UI to react
            except Exception as e:
                await self.client.emit("on_warning", f"Error trying to close chat with Escape: {e}")

    async def open(
        self,
        chat_name: str,
        timeout: int = DEFAULT_WAIT_TIMEOUT,
        open_via_url: bool = False,
        is_group: Optional[bool] = None,
    ) -> bool:
        """
        Open a chat by name.

        Args:
            chat_name: Name of the chat to open
            timeout: Maximum time to wait in milliseconds
            open_via_url: If True, forces opening via URL (for phone numbers)
            is_group: If set, the chat must be a group (True) or a contact (False)

        Returns:
            True if chat was opened successfully, False otherwise
        """
        return await self.wa_elements.open(
            chat_name, timeout, open_via_url=open_via_url, is_group=is_group
        )

    async def search_conversations(self, query: str, close: bool = True) -> List[Dict[str, Any]]:
        """
        Search for conversations by term.

        Args:
            query: Search term
            close: If True, closes the search after completion

        Returns:
            List of matching conversations
        """
        if not await self.client.wait_until_logged_in():
            return []
        try:
            return await self.wa_elements.search_chats(query, close)
        except Exception as e:
            await self.client.emit("on_error", f"Search error: {e}")
            return []

    async def collect_messages(
        self,
        own_push_names: Optional[Union[str, list]] = None,
        dispose: bool = False,
    ) -> List[Union[Message, FileMessage, VoiceMessage]]:
        """
        Collect all currently visible messages in the active chat.

        Scans all visible message containers and returns a list of Message,
        FileMessage, or VoiceMessage instances.

        Args:
            own_push_names: Optional account push names identifying own
                bubbles (e.g. ["Bikes Amigorena"]). Last-resort fallback
                only: forwarded to Message.from_element and consulted when
                tail + class + data-id + positional + group are all
                inconclusive. Compared accent/case-insensitively. The
                dispose: When True, release each message's container handle
                before returning. Use for data-only consumers (bots that
                only read text/sender/timestamp) to avoid accumulating DOM
                handles in the renderer; keep False (default) so react()
                and download() still work.
                default path (None) classifies direction config-free via
                positional alignment and group inheritance.

        Direction contract (precedence is DIRECTION_ORDER in
        whatsplay.object.message; config-free first):
        tail (ground truth) > class / data-id (opportunistic, outrank
        group) > group inheritance (tail-delimited groups, direction never
        leaks across an outgoing/incoming boundary) > positional
        inner-bubble alignment (right = outgoing, left = incoming;
        inconclusive geometry abstains) > sender identity (last resort).

        Sender inheritance contract:
            Sender-less continuation bubbles inherit the previous bubble's
            sender for DISPLAY only (sender_inherited=True). Consumers must
            use is_outgoing / is_from_self() for skip logic, never the
            inherited sender. Direction is preserved through inheritance: a
            sender-less bubble with no direction signal of its own inherits
            the group direction; a bubble with its own positive signal
            (including position-out/position-in) keeps it.

        Returns:
            List of Message, FileMessage, or VoiceMessage instances
        """
        results: List[Union[Message, FileMessage, VoiceMessage]] = []

        # ── Scroll up to trigger WhatsApp's virtual list to load older messages ──
        try:
            await self._page.evaluate("""
                () => {
                    const scroller = document.querySelector('div[role="application"]')?.parentElement
                        || document.querySelector('[data-virtualized="false"]')?.closest('[style*="overflow"]')
                        || document.querySelector('div[tabindex="-1"]');
                    if (scroller && scroller.scrollTop !== undefined) {
                        scroller.scrollTop = 0;
                    }
                }
            """)
            await asyncio.sleep(1.5)
        except Exception:
            pass

        # Wait for message containers to appear in the DOM
        for _ in range(10):
            count = await self._page.evaluate(
                """() => document.querySelectorAll('div[data-testid^="conv-msg-"]').length"""
            )
            if count > 0:
                break
            await asyncio.sleep(0.5)
        else:
            # Logear QUE chat y en que URL fallo: sin esto no se puede
            # distinguir un chat vacio de un selector roto o una pestana
            # en la pantalla equivocada.
            try:
                _url = self._page.url
                _title = await self._page.title()
                _pane = await self._page.evaluate(
                    """() => document.querySelector('#main') ? 'main-present' : 'no-main'"""
                )
            except Exception:
                _url, _title, _pane = "?", "?", "?"
            logger.warning(
                "collect_messages: no message containers found after 5s "
                "(url=%s pane=%s title=%r)", _url, _pane, _title[:60]
            )

        msg_elements = await self._page.query_selector_all('div[data-testid^="conv-msg-"]')
        logger.debug("collect_messages: %d containers found", len(msg_elements))
        # One page round trip for every bubble instead of one per bubble.
        bubbles = await _model_bubbles(self._page)
        # Modules unreachable: DOM text and time, no per-bubble retries, kinds unknown.
        model_texts, model_kinds, model_times = bubbles if bubbles is not None else ({}, {}, {})

        last_sender = ""
        last_is_outgoing = False
        for i, elem in enumerate(msg_elements):
            voice_msg = await VoiceMessage.from_element(elem, self._page, own_push_names, model_texts=model_texts)
            if voice_msg:
                self._inherit_sender(voice_msg, last_sender, last_is_outgoing)
                if voice_msg.sender:
                    last_sender = voice_msg.sender
                    last_is_outgoing = voice_msg.is_outgoing
                results.append(voice_msg)
                continue

            file_msg = await FileMessage.from_element(elem, self._page, own_push_names, model_texts=model_texts)
            if file_msg:
                self._inherit_sender(file_msg, last_sender, last_is_outgoing)
                if file_msg.sender:
                    last_sender = file_msg.sender
                    last_is_outgoing = file_msg.is_outgoing
                results.append(file_msg)
                continue

            simple_msg = await Message.from_element(elem, self._page, own_push_names, model_texts=model_texts)
            if simple_msg:
                self._inherit_sender(simple_msg, last_sender, last_is_outgoing)
                if simple_msg.sender:
                    last_sender = simple_msg.sender
                    last_is_outgoing = simple_msg.is_outgoing
                results.append(simple_msg)

        self._apply_group_tail_inheritance(results)
        self._attach_kinds(results, model_kinds)
        self._attach_times(results, model_times)

        if dispose:
            # Data-only consumers (bots that read text/sender/timestamp and
            # never call react/download) should release the container handles
            # right away: each one pins a DOM node in the renderer, and a poll
            # loop reading chats every few seconds accumulates thousands of
            # them until the V8 heap cannot commit and the renderer crashes
            # with SIGTRAP ("Target crashed"). Interactive consumers keep the
            # default dispose=False so react()/download() still work.
            for _msg in results:
                await _msg.dispose()

        return results

    @staticmethod
    def _inherit_sender(
        msg: Union[Message, FileMessage, VoiceMessage],
        last_sender: str,
        last_is_outgoing: bool,
    ) -> None:
        """Stamp a sender-less continuation bubble with display attribution.

        Inherits the previous sender for display only (sender_inherited=True)
        so skip logic keyed on sender can never see a propagated own push
        name. Direction is preserved at this stage: bubbles without their
        own positive signal (direction_signal == "none") inherit the
        previous direction; bubbles carrying their own signal keep the
        is_outgoing computed from the DOM. The group-tail step running
        after collection may still override a positional signal with the
        group leader direction (group outranks positional).
        """
        if msg.sender or not last_sender:
            return
        msg.sender = last_sender
        msg.sender_inherited = True
        if msg.direction_signal == DirectionSignal.NONE:
            msg.is_outgoing = last_is_outgoing

    @staticmethod
    def _attach_kinds(messages, model_kinds: Dict[str, str]) -> None:
        """Set each message's kind from WhatsApp's message model (by bare id)."""
        for msg in messages:
            msg_id = getattr(msg, "msg_id", "") or ""
            msg.kind = model_kinds.get(_bare_msg_id(msg_id)) if msg_id else None

    @staticmethod
    def _attach_times(messages, model_times: Dict[str, datetime]) -> None:
        """Set each message's time from WhatsApp's message model (by bare id).

        Many bubbles carry no data-pre-plain-text, and those were stamped with
        the time of the read. A message the model does not have keeps the time
        read from the page.
        """
        for msg in messages:
            sent_at = model_times.get(_bare_msg_id(getattr(msg, "msg_id", "") or ""))
            if sent_at:
                msg.timestamp = sent_at

    @staticmethod
    def _apply_group_tail_inheritance(
        msgs: List[Union[Message, FileMessage, VoiceMessage]],
    ) -> None:
        """Propagate tail ground truth within tail-delimited groups.

        Applies the group layers of DIRECTION_ORDER (group-out/group-in):
        continuations with no signal of their own (none: no tail, class,
        data-id, or positional side) inherit direction from the nearest
        sibling carrying an explicit tail signal in the same group — and so
        do continuations carrying a positional signal, because live
        evidence proved positional can lie (v3 row geometry; Sept 2026
        quoted-voice bubble). Groups start at tail-out/tail-in leaders, so
        direction never leaks across an outgoing/incoming boundary, and
        leaderless groups are left untouched. Bubbles carrying a class,
        data-id, or sender-own signal keep it. Bubbles still signalless
        after this step keep "none" (incoming default) and are flagged via
        the fallback counter + log (fail-safe, never silent).
        """
        if not msgs:
            return
        groups: List[List[Union[Message, FileMessage, VoiceMessage]]] = []
        current: List[Union[Message, FileMessage, VoiceMessage]] = []
        for msg in msgs:
            if msg.direction_signal in (
                DirectionSignal.TAIL_OUT,
                DirectionSignal.TAIL_IN,
            ) and current:
                groups.append(current)
                current = [msg]
            else:
                current.append(msg)
        if current:
            groups.append(current)
        for group in groups:
            leader_outgoing: Optional[bool] = None
            for msg in group:
                if msg.direction_signal == DirectionSignal.TAIL_OUT:
                    leader_outgoing = True
                    break
                if msg.direction_signal == DirectionSignal.TAIL_IN:
                    leader_outgoing = False
                    break
            if leader_outgoing is None:
                continue
            for msg in group:
                if msg.direction_signal in (
                    DirectionSignal.NONE,
                    DirectionSignal.POSITION_OUT,
                    DirectionSignal.POSITION_IN,
                ):
                    msg.is_outgoing = leader_outgoing
                    msg.direction_signal = (
                        DirectionSignal.GROUP_OUT
                        if leader_outgoing
                        else DirectionSignal.GROUP_IN
                    )
        for msg in msgs:
            if msg.direction_signal == DirectionSignal.NONE:
                _flag_direction_fallback(msg.msg_id)

    async def react_to_last_message(self, emoji: str) -> bool:
        """
        React to the last visible message in the current chat.

        Args:
            emoji: The emoji to react with (e.g., "👍", "❤️")

        Returns:
            True if reaction was successful, False otherwise
        """
        try:
            messages = await self.collect_messages()
            if not messages:
                await self.client.emit("on_warning", "No messages found to react to.")
                return False

            last_message = messages[-1]
            await last_message.react(emoji)
            return True
        except Exception as e:
            await self.client.emit("on_error", f"Error reacting to last message: {e}")
            return False

    async def download_all_files(
        self, carpeta: Optional[str] = None, detect_codecs: bool = True
    ) -> List[Dict[str, Any]]:
        """
        Download all file attachments from the current chat.

        Args:
            carpeta: Optional custom download directory path
            detect_codecs: If True, detect codec info for each file

        Returns:
            List of dicts with file path and codec info
        """
        if not await self.client.wait_until_logged_in():
            return []

        downloads_dir = Path(carpeta) if carpeta else DEFAULT_DOWNLOADS_DIR

        saved_files: List[Dict[str, Any]] = []
        messages = await self.collect_messages()

        for msg in messages:
            file_path = None
            if isinstance(msg, FileMessage):
                file_path = await msg.download(self._page, downloads_dir)
            elif isinstance(msg, VoiceMessage):
                file_path = await msg.download(self._page, downloads_dir)

            if file_path:
                file_info = {"path": file_path, "type": type(msg).__name__}
                if detect_codecs:
                    file_info["codec"] = detect_codec(file_path)
                saved_files.append(file_info)

        return saved_files

    async def download_file_by_index(
        self, index: int, carpeta: Optional[str] = None, detect_codecs: bool = True
    ) -> Optional[Dict[str, Any]]:
        """
        Download a specific file by its index in the message list.

        Args:
            index: Zero-based index of the file to download
            carpeta: Optional custom download directory path
            detect_codecs: If True, detect codec info for the file

        Returns:
            Dict with path, type, and codec info, or None if failed
        """
        if not await self.client.wait_until_logged_in():
            return None

        downloads_dir = Path(carpeta) if carpeta else DEFAULT_DOWNLOADS_DIR

        messages = await self.collect_messages()
        downloadable = [m for m in messages if isinstance(m, (FileMessage, VoiceMessage))]

        if index < 0 or index >= len(downloadable):
            return None

        msg = downloadable[index]
        file_path = await msg.download(self._page, downloads_dir)

        if not file_path:
            return None

        result = {"path": file_path, "type": type(msg).__name__}
        if detect_codecs:
            result["codec"] = detect_codec(file_path)

        return result

    def _opened_target(self, chat_query: str, open_via_url: bool) -> str:
        """Title the composer must name after open(): a URL open of a saved
        contact shows the contact's name, which open() verified and recorded."""
        if open_via_url and self.wa_elements.last_opened_title:
            return self.wa_elements.last_opened_title
        return chat_query

    async def _ensure_composer_targets(
        self, input_box, chat_name: str, is_group: Optional[bool] = None
    ) -> bool:
        """Last check before typing, on the very element that will receive the text.

        Its own aria-label must name the target chat ("Escribir un mensaje para
        <chat>"). The header is not enough: it does not say which editor has
        the text, and an unknown label (another language, a caption box) is
        refused rather than guessed.
        """
        try:
            label = await input_box.get_attribute("aria-label")
        except Exception:
            label = None
        parsed = parse_composer_label(label)
        ok = parsed is not None and same_chat(parsed[1], chat_name)
        if ok and is_group is not None:
            ok = parsed[0] == ("group" if is_group else "chat")
        if ok:
            return True
        logger.error("Refusing to write: composer is %r, target is %r", label, chat_name)
        await self.client.emit(
            "on_error", f"Composer is {label!r}, not {chat_name!r}; nothing was written"
        )
        return False

    async def send_message(
        self,
        chat_query: str,
        message: str,
        open_via_url: bool = False,
        is_group: Optional[bool] = None,
    ) -> bool:
        """
        Send a text message to a chat.

        Args:
            chat_query: Name or identifier of the chat
            message: Text message to send
            open_via_url: If True, opens the chat via URL before sending

        Returns:
            True if message was sent successfully, False otherwise
        """
        async with self.client._page_lock:
            logger.info("Sending message to %r", chat_query)
            if not await self.client.wait_until_logged_in():
                return False

            try:
                opened = await self.open(chat_query, open_via_url=open_via_url, is_group=is_group)
                if not opened:
                    await self.client.emit("on_error", f"Could not open chat: {chat_query}")
                    return False
                logger.info("Chat %r opened, sending message", chat_query)

                input_box = await self._page.wait_for_selector(
                    loc.ACTIVE_CHAT_COMPOSER, timeout=DEFAULT_WAIT_TIMEOUT
                )
                if not input_box:
                    await self.client.emit(
                        "on_error",
                        "Could not find text input box for sending message",
                    )
                    return False
                target = self._opened_target(chat_query, open_via_url)
                if not await self._ensure_composer_targets(input_box, target, is_group):
                    return False

                await input_box.click()
                await input_box.fill(message)
                # Only send if the box holds the message: stray keystrokes that
                # landed here earlier would go out with it.
                typed = await input_box.inner_text()
                if not composer_holds(typed, message):
                    logger.error("Composer holds %r, not the message; not sending", typed[:80])
                    await input_box.fill("")
                    await self.client.emit(
                        "on_error", f"Composer text did not match the message for {chat_query!r}"
                    )
                    return False
                before_ids = await self._message_ids()
                # Enter goes to the composer itself, not to whatever has focus.
                await input_box.press("Enter")

                confirmed = await self.wait_for_sent_confirmation(before_ids, DEFAULT_WAIT_TIMEOUT)
                if not confirmed:
                    logger.warning(
                        "Message to %r sent but not confirmed by server", chat_query
                    )
                    return False

                return True

            except Exception as e:
                await self.client.emit("on_error", f"Error sending message: {e}")
                return False
            finally:
                await self.close()

    async def _bubbles(self) -> List[Dict[str, Any]]:
        """data-id of every message in the open chat, and whether it shows a
        delivery status (only outgoing messages do)."""
        status = loc.MSG_STATUS_CONFIRMED
        if status.startswith("css="):  # str.removeprefix needs 3.9; we support 3.8
            status = status[len("css="):]
        try:
            rows = await self._page.evaluate(
                """([container, status]) => Array.from(
                    document.querySelectorAll('#main ' + container)
                ).map(e => ({id: e.getAttribute('data-id'), status: !!e.querySelector(status)}))""",
                [loc.MESSAGE_CONTAINER, status],
            )
        except Exception:
            return []
        return rows if isinstance(rows, list) else []

    async def _message_ids(self) -> set:
        return {row.get("id") for row in await self._bubbles()}

    async def wait_for_sent_confirmation(self, before_ids: set, timeout: int = DEFAULT_WAIT_TIMEOUT) -> bool:
        """Wait until a message that was not in `before_ids` shows a delivery
        status ("Enviado", "Entregado", "Leído") in the open chat.

        An older outgoing message that is already read never counts. Verified
        live 2026-10-20: a just-sent bubble gets a new data-id and a status span.
        """
        deadline = time.monotonic() + timeout / 1000
        while True:
            for row in await self._bubbles():
                if row.get("id") not in before_ids and row.get("status"):
                    return True
            if time.monotonic() >= deadline:
                logger.warning("No new message with a delivery status within %dms", timeout)
                return False
            await asyncio.sleep(0.5)

    async def wait_for_whatsapp_ready(self, timeout=30000) -> bool:
        try:
            last_msg = self._page.locator(loc.MESSAGE_CONTAINER).last
            await last_msg.locator(loc.MSG_STATUS_CONFIRMED).wait_for(state="visible", timeout=timeout)
            logger.debug("Message confirmed by the server (tick seen)")
            return True
        except Exception:
            logger.warning(
                "Message not confirmed within %dms (server tick not seen)", timeout
            )
            return False

    # You continue with the message sending...
    async def send_file(
        self,
        chat_name: str,
        path: str,
        open_via_url: bool = False,
        is_group: Optional[bool] = None,
    ) -> bool:
        """
        Send a file attachment to a chat.

        Args:
            chat_name: Name of the chat to send the file to
            path: Absolute path to the file to send
            open_via_url: If True, opens the chat via URL (required for phone numbers)

        Returns:
            True if file was sent successfully, False otherwise
        """
        async with self.client._page_lock:
            try:
                if not os.path.isfile(path):
                    msg = f"File does not exist: {path}"
                    await self.client.emit("on_error", msg)
                    return False

                if not await self.client.wait_until_logged_in():
                    msg = "Could not log in"
                    await self.client.emit("on_error", msg)
                    return False

                if not await self.open(chat_name, open_via_url=open_via_url, is_group=is_group):
                    msg = f"Could not open chat: {chat_name}"
                    await self.client.emit("on_error", msg)
                    return False

                composer = await self._page.wait_for_selector(
                    loc.ACTIVE_CHAT_COMPOSER, timeout=DEFAULT_WAIT_TIMEOUT
                )
                try:
                    target = self._opened_target(chat_name, open_via_url)
                    if not await self._ensure_composer_targets(composer, target, is_group):
                        return False
                finally:
                    await _safe_dispose(composer)

                attach_btn = await self._page.wait_for_selector(loc.ATTACH_BUTTON, timeout=5000)
                await attach_btn.click()
                await asyncio.sleep(1.5)

                # Usar el file chooser de Playwright: intercepta el diálogo nativo de
                # selección de archivos y funciona TAMBIÉN en headless (el input accept="*"
                # solo se crea cuando se abre ese diálogo, que en headless no aparece).
                # 1) Registrar el file chooser ANTES de clickear "Documento"
                async with self._page.expect_file_chooser(timeout=15000) as fc_info:
                    doc_btn = self._page.locator(
                        "button[aria-label='Documento'], button[aria-label='Document']"
                    ).first
                    if await doc_btn.count():
                        await doc_btn.click()
                    else:
                        # fallback: usar el primer input de archivos
                        fallback = self._page.locator(loc.FILE_INPUT).first
                        await fallback.click()
                    file_chooser = await fc_info.value

                await file_chooser.set_files(path)
                await asyncio.sleep(5)
                # El botón de enviar real es el DIV role=button (el SPAN interno no dispara)
                send_btn_loc = self._page.locator(loc.SEND_BUTTON).first
                await send_btn_loc.wait_for(state="visible", timeout=DEFAULT_WAIT_TIMEOUT)
                before_ids = await self._message_ids()
                await send_btn_loc.click()
                confirmed = await self.wait_for_sent_confirmation(before_ids, DEFAULT_WAIT_TIMEOUT)
                if not confirmed:
                    logger.warning("File to %r sent but not confirmed by server", chat_name)
                return confirmed
            except Exception as e:
                await self.client.emit("on_error", f"Error sending file: {e}")
                return False

    async def new_group(self, group_name: str, members: List[str]) -> bool:
        """
        Create a new WhatsApp group.

        Args:
            group_name: Name for the new group
            members: List of member names to add to the group

        Returns:
            True if group was created successfully, False otherwise
        """
        return await self.wa_elements.new_group(group_name, members)

    async def add_members_to_group(self, group_name: str, members: List[str]) -> bool:
        """
        Add members to an existing group.

        Args:
            group_name: Name of the group
            members: List of member names to add

        Returns:
            True if members were added successfully, False otherwise
        """
        try:
            if not await self.open(group_name):
                await self.client.emit("on_error", f"Could not open group '{group_name}'")
                return False

            success = await self.wa_elements.add_members_to_group(group_name, members)
            return success

        except Exception as e:
            await self.client.emit("on_error", f"Error adding members to group '{group_name}': {e}")
            return False
