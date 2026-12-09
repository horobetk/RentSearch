"""
Telegram Bot Client for RentSearch.
Sends interactive apartment listing cards with photos, price breakdowns,
decision buttons (Inspect / Pass), landlord chat links, and WebApp integration.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional
import requests

from src.models.listing import EnrichedListing
from src.telegram.outreach_generator import OutreachGenerator

logger = logging.getLogger("rentsearch.telegram.bot")

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"


def truncate_html(text: str, max_len: int = 1024, suffix: str = "...") -> str:
    """Safely truncates an HTML string to max_len characters while preserving valid tag balance.

    Ensures total string length including closing tags and suffix does not exceed max_len.
    """
    if len(text) <= max_len:
        return text

    tag_pattern = re.compile(r"(<[^>]+>)")
    tokens = tag_pattern.split(text)

    open_tags: List[str] = []
    result: List[str] = []
    current_len = 0

    for token in tokens:
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            tag_content = token[1:-1].strip()
            if not tag_content:
                continue
            if tag_content.startswith("/"):
                # Closing tag, e.g. </b>
                parts = tag_content[1:].split()
                if not parts:
                    continue
                tag_name = parts[0].lower()
                if open_tags and open_tags[-1] == tag_name:
                    open_tags.pop()
                    result.append(token)
                    current_len += len(token)
                elif tag_name in open_tags:
                    open_tags.remove(tag_name)
                    result.append(token)
                    current_len += len(token)
            elif tag_content.endswith("/"):
                # Self-closing tag, e.g. <br/>
                result.append(token)
                current_len += len(token)
            else:
                # Opening tag, e.g. <b> or <a href="...">
                parts = tag_content.split()
                if not parts:
                    continue
                tag_name = parts[0].lower()
                closing_tag_len = len(tag_name) + 3
                closing_all_len = sum(len(t) + 3 for t in open_tags) + closing_tag_len
                if current_len + len(token) + len(suffix) + closing_all_len > max_len:
                    break
                open_tags.append(tag_name)
                result.append(token)
                current_len += len(token)
        else:
            # Plain text token
            closing_all_len = sum(len(t) + 3 for t in open_tags)
            avail = max_len - current_len - len(suffix) - closing_all_len
            if avail <= 0:
                break
            if len(token) <= avail:
                result.append(token)
                current_len += len(token)
            else:
                truncated_piece = token[:avail]
                # Avoid breaking HTML entities like &amp; or &#123;
                last_amp = truncated_piece.rfind("&")
                if last_amp != -1 and ";" not in truncated_piece[last_amp:]:
                    truncated_piece = truncated_piece[:last_amp]
                result.append(truncated_piece)
                current_len += len(truncated_piece)
                break

    result.append(suffix)
    for tag_name in reversed(open_tags):
        result.append(f"</{tag_name}>")

    return "".join(result)



class TelegramBotClient:
    """Sends enriched rental listing cards and outreach actions to Telegram."""

    def __init__(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        webapp_url: Optional[str] = None,
        timeout: int = 10,
        mock_mode: Optional[bool] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.bot_token = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        raw_url = (webapp_url if webapp_url is not None else os.getenv("TELEGRAM_WEBAPP_URL", "")).strip()
        while raw_url.endswith("/"):
            raw_url = raw_url.rstrip("/")
        self.webapp_url = raw_url
        self.timeout = timeout
        self.session = session or requests.Session()

        if mock_mode is not None:
            self.mock_mode = mock_mode
        else:
            self.mock_mode = not self.is_configured()

        self.outreach_gen = OutreachGenerator()

    def is_configured(self) -> bool:
        """Verify whether bot token is a valid non-placeholder value."""
        if not self.bot_token:
            return False
        placeholders = ["your_bot_token", "YOUR_BOT_TOKEN", "123456:ABC-DEF", "none"]
        return not any(ph in self.bot_token for ph in placeholders)

    def _api_call(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Call Telegram Bot API or mock if in mock mode."""
        if self.mock_mode:
            logger.info("[Telegram Mock] API call '%s' with payload: %s", method, payload.get("chat_id"))
            return {"ok": True, "result": {"message_id": 9999, "mock": True}}

        url = TELEGRAM_API_BASE.format(token=self.bot_token, method=method)
        try:
            resp = self.session.post(url, json=payload, timeout=self.timeout)
            data = resp.json()
            if not resp.ok or not data.get("ok"):
                logger.warning("Telegram API error (%s): %s", resp.status_code, data)
                return {"ok": False, "error": data.get("description", str(resp.status_code))}
            return data
        except Exception as e:
            logger.warning("Failed to connect to Telegram API (%s): %s", method, e)
            return {"ok": False, "error": str(e)}

    def edit_message_text(
        self,
        chat_id: str,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "HTML",
    ) -> Dict[str, Any]:
        """Edits text and inline keyboard of an existing Telegram message in-place."""
        payload = {
            "chat_id": str(chat_id),
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
            "disable_web_page_preview": True,
        }
        res = self._api_call("editMessageText", payload)
        err = str(res.get("error", "") or res.get("description", "")).lower()
        if not res.get("ok") and "message is not modified" in err:
            logger.debug("Message %s in chat %s not modified; suppressing error.", message_id, chat_id)
            return {"ok": True, "result": True, "not_modified": True}
        return res

    def edit_message_caption(
        self,
        chat_id: str,
        message_id: int,
        caption: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "HTML",
    ) -> Dict[str, Any]:
        """Edits caption and inline keyboard of an existing Telegram media/photo message in-place."""
        payload = {
            "chat_id": str(chat_id),
            "message_id": message_id,
            "caption": caption,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
        }
        res = self._api_call("editMessageCaption", payload)
        err = str(res.get("error", "") or res.get("description", "")).lower()
        if not res.get("ok") and "message is not modified" in err:
            logger.debug("Message caption %s in chat %s not modified; suppressing error.", message_id, chat_id)
            return {"ok": True, "result": True, "not_modified": True}
        return res

    def edit_message_reply_markup(
        self,
        chat_id: str,
        message_id: int,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Edits reply markup of an existing Telegram message in-place."""
        payload = {
            "chat_id": str(chat_id),
            "message_id": message_id,
            "reply_markup": reply_markup,
        }
        res = self._api_call("editMessageReplyMarkup", payload)
        err = str(res.get("error", "") or res.get("description", "")).lower()
        if not res.get("ok") and "message is not modified" in err:
            logger.debug("Message %s markup in chat %s not modified; suppressing error.", message_id, chat_id)
            return {"ok": True, "result": True, "not_modified": True}
        return res

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: Optional[str] = None,
        show_alert: bool = False,
    ) -> Dict[str, Any]:
        """Acknowledges incoming callback query immediately to dismiss client loading state."""
        payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        if show_alert:
            payload["show_alert"] = show_alert
        return self._api_call("answerCallbackQuery", payload)

    def build_card_caption(
        self,
        listing: Any,
        outreach_text: Optional[str] = None,
        custom_dest_name: Optional[str] = None,
        transit_duration_min: Optional[float] = None,
    ) -> str:
        """Constructs Telegram card caption conforming to R5 & R6:
        - Commute rendering: '🚗 На авто: X мин | 🚌 Общ. транспортом: Y мин'
        - Eliminates redundant structured fields after '💡'
        - Max caption length <= 1024 characters
        """
        if isinstance(listing, dict):
            data = listing
        elif hasattr(listing, "to_export_row"):
            data = listing.to_export_row()
        elif hasattr(listing, "model_dump"):
            data = listing.model_dump()
        elif hasattr(listing, "dict"):
            data = listing.dict()
        else:
            data = getattr(listing, "__dict__", {})

        ai_sub = data.get("ai") if isinstance(data.get("ai"), dict) else {}
        geo_sub = data.get("geo") if isinstance(data.get("geo"), dict) else {}

        # Score icon
        score = data.get("suitability_score") or ai_sub.get("suitability_score") or 0
        if score >= 80:
            score_badge = f"🟢 <b>AI Score: {score}/100</b>"
        elif score >= 60:
            score_badge = f"🟡 <b>AI Score: {score}/100</b>"
        else:
            score_badge = f"🔴 <b>AI Score: {score}/100</b>"

        # Price formatting
        country_val = str(data.get("country", "")).lower()
        curr = data.get("currency") or ("PLN" if "pol" in country_val else "EUR")
        total_cost = (
            data.get("true_monthly_cost")
            or ai_sub.get("true_total_monthly_cost")
            or data.get("effective_price")
            or data.get("price_pln")
            or data.get("price_eur")
            or 0.0
        )
        base_rent = (
            data.get("price_pln")
            or data.get("price_eur")
            or ai_sub.get("base_rent")
            or data.get("effective_price")
            or 0.0
        )
        admin_fee = data.get("admin_fee") or ai_sub.get("admin_fee") or 0.0

        try:
            total_cost = float(total_cost)
        except (ValueError, TypeError):
            total_cost = 0.0
        try:
            base_rent = float(base_rent)
        except (ValueError, TypeError):
            base_rent = 0.0
        try:
            admin_fee = float(admin_fee)
        except (ValueError, TypeError):
            admin_fee = 0.0

        title_esc = html.escape(str(data.get("title") or "Mieszkanie"))
        city_esc = html.escape(str(data.get("city") or ""))

        # Area and price per m²
        area_sqm = data.get("area_sqm") or getattr(listing, "area_sqm", None)
        try:
            area_sqm = float(area_sqm) if area_sqm is not None else 0.0
        except (ValueError, TypeError):
            area_sqm = 0.0

        base_for_sqm = base_rent if base_rent > 0 else total_cost
        if area_sqm > 0 and total_cost > 0:
            sqm_price = round(base_for_sqm / area_sqm, 1)
            sqm_unit = "zł/m²" if curr == "PLN" else f"{curr}/m²"
            price_line = f"💰 <b>Полная стоимость: {total_cost:,.0f} {curr} / мес ({sqm_price:.1f} {sqm_unit})</b>"
        else:
            price_line = f"💰 <b>Полная стоимость: {total_cost:,.0f} {curr} / мес</b>"

        # Price drop detection
        price_drop = data.get("price_drop") or getattr(listing, "price_drop", None)
        price_drop_pct = data.get("price_drop_percent") or getattr(listing, "price_drop_percent", None)
        try:
            drop = float(price_drop) if price_drop is not None else 0.0
        except (ValueError, TypeError):
            drop = 0.0
        try:
            pct = float(price_drop_pct) if price_drop_pct is not None else 0.0
        except (ValueError, TypeError):
            pct = 0.0

        lines = [
            f"{score_badge} | 📍 <b>{city_esc}</b>",
            f"🏠 <b>{title_esc}</b>",
            "",
            price_line,
            f"   • Аренда: {base_rent:,.0f} {curr} | Чинш/сборы: {admin_fee:,.0f} {curr}",
        ]

        if drop > 0:
            pct_str = f"{int(pct)}%" if pct == int(pct) else f"{pct:.1f}%"
            lines.append(f"<b>🔥 Снижение цены: -{drop:,.0f} {curr} (-{pct_str})</b>")

        # Commute rendering: Driving and Public Transit
        car_duration = data.get("center_duration_min")
        if car_duration is None:
            car_duration = geo_sub.get("city_center_duration_min")
        if car_duration is None:
            car_duration = 20.0
        try:
            car_duration = float(car_duration)
        except (ValueError, TypeError):
            car_duration = 20.0

        trans_duration = transit_duration_min if transit_duration_min is not None else data.get("transit_duration_min")
        if trans_duration is None:
            trans_duration = geo_sub.get("transit_duration_min")
        if trans_duration is None:
            trans_duration = max(car_duration + 5.0, car_duration * 1.35 + 4.0)
        try:
            trans_duration = float(trans_duration)
        except (ValueError, TypeError):
            trans_duration = max(car_duration + 5.0, car_duration * 1.35 + 4.0)

        dest_str = f" до {html.escape(custom_dest_name)}" if custom_dest_name else ""
        lines.append(f"🚗 На авто: {car_duration:.0f} мин | 🚌 Общ. транспортом: {trans_duration:.0f} мин{dest_str}")

        sm_name = data.get("supermarket_name") or geo_sub.get("nearest_supermarket_name")
        if sm_name:
            sm_walk = data.get("supermarket_walk_min")
            if sm_walk is None:
                sm_walk = geo_sub.get("nearest_supermarket_walk_min")
            walk_str = f" ({sm_walk:.0f} мин пешком)" if sm_walk is not None else ""
            lines.append(f"🛒 <b>Супермаркет:</b> {html.escape(str(sm_name))}{walk_str}")

        # Hazards & Renovation
        hazards = data.get("hazard_flags") or geo_sub.get("hazard_flags")
        if isinstance(hazards, list):
            hazards = "; ".join(hazards) if hazards else None
        parks = data.get("parks_count") or geo_sub.get("parks_count_within_1km") or 0
        if hazards and hazards not in ("None", "Not Evaluated"):
            lines.append(f"⚠️ <b>Предупреждение:</b> {html.escape(str(hazards))}")
        elif parks:
            p_n = int(parks)
            if p_n % 10 == 1 and p_n % 100 != 11:
                p_word = "парк"
            elif 2 <= (p_n % 10) <= 4 and not (12 <= (p_n % 100) <= 14):
                p_word = "парка"
            else:
                p_word = "парков"
            lines.append(f"🌿 <b>Экология:</b> Чистая зона ({p_n} {p_word} рядом)")

        renovation = data.get("renovation_grade") or ai_sub.get("renovation_grade")
        pets = data.get("pet_policy") or ai_sub.get("pet_policy")
        if renovation or pets:
            renov_str = html.escape(str(renovation)) if renovation else "Standard"
            pets_str = html.escape(str(pets)) if pets else "Unknown"
            lines.append(f"✨ <b>Ремонт:</b> {renov_str} | 🐾 <b>Животные:</b> {pets_str}")

        red_flags = data.get("red_flags") or ai_sub.get("red_flags")
        if isinstance(red_flags, list):
            red_flags = "; ".join(red_flags) if red_flags else None
        if red_flags and red_flags not in ("None", "Not Evaluated"):
            lines.append(f"🚩 <b>Условия:</b> {html.escape(str(red_flags))}")

        # Anti-Scam & Price Anomaly Protection
        try:
            from src.models.listing import detect_scam_warnings
            scam_warns = detect_scam_warnings(data)
            if scam_warns:
                lines.append(f"🛡️ <b>Безопасность:</b> {html.escape('; '.join(scam_warns[:2]))}")
        except Exception:
            pass

        # UI Cleanup: omit redundant structured duplicates after 💡
        summary = (
            data.get("ai_summary")
            or data.get("summary")
            or ai_sub.get("summary")
            or data.get("description")
        )
        if summary and isinstance(summary, str) and summary.strip():
            text_to_filter = summary
            if "💡" in summary:
                parts = summary.split("💡", 1)
                text_to_filter = parts[1].strip()
            dup_pattern = re.compile(
                r"\b(полная\s+стоимость|цена|цены|чинш|комнат\w*|аренд\w*|koszt\w*|czynsz\w*|pok[oó]j|pokoi|pokoj[eę]|pokojow\w*|szacowan\w*|całkowit\w*|miesięczn\w*|standard\b|m²|sqm|pln\b|eur\b|zł\b)",
                re.IGNORECASE | re.UNICODE,
            )
            sentences = [s.strip() for s in text_to_filter.replace("\n", ". ").split(". ") if s.strip()]
            cleaned_sentences = [
                s for s in sentences if not dup_pattern.search(s)
            ]
            clean_after = ". ".join(cleaned_sentences).strip()
            if clean_after:
                lines.append(f"\n💡 <i>{html.escape(clean_after[:250])}</i>")

        caption = "\n".join(lines)
        return truncate_html(caption, max_len=1024)

    def build_inline_keyboard(self, listing: Any) -> Dict[str, Any]:
        """Constructs 2x2 inline action buttons conforming to R5:
        Row 1: 🔗 Осмотреть (URL), ❤️ В избранное (callback: fav:<cid>)
        Row 2: 👎 Пропустить (callback: pass:<cid>), 💬 Написать продавцу на сайте (URL)
        Row 3 (Optional): 📱 Mini App button (if webapp_url configured)
        """
        lid = (
            getattr(listing, "id", None)
            or (listing.get("id") if isinstance(listing, dict) else None)
            or getattr(listing, "composite_id", "")
            or (listing.get("composite_id") if isinstance(listing, dict) else "")
        )
        url = getattr(listing, "url", None) or (
            listing.get("url") if isinstance(listing, dict) else ""
        ) or ""

        has_valid_url = isinstance(url, str) and url.strip().startswith(("http://", "https://"))
        clean_url = url.strip() if has_valid_url else ""

        row1: List[Dict[str, Any]] = []
        if has_valid_url:
            row1.append({"text": "🔗 Осмотреть", "url": clean_url})
        row1.append({"text": "❤️ В избранное", "callback_data": f"fav:{lid}"})

        row2: List[Dict[str, Any]] = [
            {"text": "👎 Пропустить", "callback_data": f"pass:{lid}"},
        ]
        if has_valid_url:
            row2.append({"text": "💬 Написать продавцу на сайте", "url": clean_url})

        keyboard: List[List[Dict[str, Any]]] = [row1, row2]

        # Row 3: Optional MiniApp button (no standalone copy button!)
        if self.webapp_url:
            web_url = f"{self.webapp_url}#{lid}"
            if self.webapp_url.startswith("https://"):
                keyboard.append([
                    {"text": "📱 Открыть карточку (Mini App)", "web_app": {"url": web_url}}
                ])
            else:
                keyboard.append([
                    {"text": "📱 Открыть карточку (Браузер)", "url": web_url}
                ])

        return {"inline_keyboard": keyboard}

    @staticmethod
    def format_wishlist_entry(item: Any) -> str:
        """Formats a compact mobile summary for a single wishlist entry (< 500 chars)."""
        if hasattr(item, "to_export_row"):
            d = item.to_export_row()
        elif hasattr(item, "model_dump"):
            d = item.model_dump()
        elif isinstance(item, dict):
            d = item
        else:
            d = getattr(item, "__dict__", {})

        raw_title = str(d.get("title") or "Квартира")
        if len(raw_title) > 200:
            raw_title = raw_title[:197] + "..."
        title = html.escape(raw_title)

        country_val = str(d.get("country", "")).lower()
        curr = d.get("currency") or ("PLN" if "pol" in country_val else "EUR")
        price = d.get("price_pln") or d.get("price_eur") or d.get("effective_price") or d.get("price") or 0.0
        try:
            price = float(price)
        except (ValueError, TypeError):
            price = 0.0

        car_min = d.get("center_duration_min") or 20.0
        try:
            car_min = float(car_min)
        except (ValueError, TypeError):
            car_min = 20.0

        trans_min = d.get("transit_duration_min") or (car_min * 1.4 + 5.0)
        try:
            trans_min = float(trans_min)
        except (ValueError, TypeError):
            trans_min = car_min * 1.4 + 5.0

        url = d.get("canonical_url") or d.get("url") or ""
        url_esc = html.escape(str(url), quote=True) if url else ""
        url_str = f'\n🔗 <a href="{url_esc}">Открыть объявление</a>' if url_esc else ""
        return (
            f"❤️ <b>{title}</b>\n"
            f"💰 {price:,.0f} {curr} | 🚗 ~{car_min:.0f} мин | 🚌 ~{trans_min:.0f} мин{url_str}"
        )

    @classmethod
    def format_wishlist_messages(cls, items: List[Any], max_chars: int = 3500) -> List[str]:
        """Formats wishlist items into one or more Telegram messages <= max_chars (under 4096 limit)."""
        if not items:
            return ["❤️ <b>Ваш список избранного пуст.</b>"]

        header = "❤️ <b>Ваш список избранных квартир:</b>\n\n"
        chunks: List[str] = []
        cur_chunk = header

        for idx, it in enumerate(items, 1):
            entry = f"{idx}. " + cls.format_wishlist_entry(it) + "\n\n"
            if len(cur_chunk) + len(entry) > max_chars:
                chunks.append(cur_chunk.strip())
                cur_chunk = entry
            else:
                cur_chunk += entry

        if cur_chunk.strip():
            chunks.append(cur_chunk.strip())
        return chunks

    def send_listing_card(
        self,
        listing: EnrichedListing,
        outreach_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send complete listing card with photo (if available) and action buttons."""
        caption = self.build_card_caption(listing, outreach_text)
        reply_markup = self.build_inline_keyboard(listing)

        # If listing has photos, send as photo with caption
        photos = listing.photos
        photo_url = photos[0] if (photos and len(photos) > 0) else None

        if photo_url and photo_url.startswith("http"):
            payload = {
                "chat_id": self.chat_id,
                "photo": photo_url,
                "caption": caption,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
            }
            res = self._api_call("sendPhoto", payload)
            if res.get("ok"):
                return res

        # Fallback to text message if no valid photo URL
        payload = {
            "chat_id": self.chat_id,
            "text": caption,
            "parse_mode": "HTML",
            "reply_markup": reply_markup,
            "disable_web_page_preview": False,
        }
        return self._api_call("sendMessage", payload)

    def send_outreach_message(self, chat_id: str, listing: EnrichedListing) -> Dict[str, Any]:
        """Sends the copyable localized outreach text directly to the user's chat."""
        msg = self.outreach_gen.generate_message(
            title=listing.title,
            country=listing.country,
            city=listing.city,
        )
        caption = (
            f"✉️ <b>Готовое сообщение арендодателю:</b>\n\n"
            f"<code>{html.escape(msg)}</code>\n\n"
            f"<i>(Нажмите на текст выше, чтобы скопировать в буфер)</i>"
        )
        keyboard = []
        if listing.url:
            keyboard.append([{"text": "🔗 Открыть чат на сайте", "url": listing.url}])

        payload = {
            "chat_id": chat_id or self.chat_id,
            "text": caption,
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": keyboard} if keyboard else None,
        }
        return self._api_call("sendMessage", payload)

    def set_chat_menu_button(
        self,
        webapp_url: Optional[str] = None,
        text: str = "📱 RentSearch",
        chat_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Configures the persistent Telegram Menu Button to open the Fullscreen Mini App."""
        target_url = (webapp_url or self.webapp_url or "").strip().rstrip("/")
        if not target_url.lower().startswith("https://"):
            return {
                "ok": False,
                "error": "Telegram Menu Button requires an HTTPS URL (e.g. GitHub Pages or tgcloud.ai).",
            }
        base_part = target_url.split("?", 1)[0]
        if base_part.endswith(".html") or "?" in target_url:
            app_url = target_url
        else:
            app_url = f"{target_url}/app.html"
        payload: Dict[str, Any] = {
            "menu_button": {
                "type": "web_app",
                "text": text[:64],
                "web_app": {"url": app_url},
            }
        }
        if chat_id:
            payload["chat_id"] = str(chat_id)
        return self._api_call("setChatMenuButton", payload)
