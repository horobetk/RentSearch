"""
RentSearch CLI Pipeline Orchestrator & Integration Engine.
Orchestrates Ingestion, Multi-Tier Deduplication, Free Geospatial Enrichment,
Multimodal AI Analysis, and Local/Sheets Export into a unified production pipeline.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from src.ai.ai_analyzer import AIAnalyzer
from src.config.settings import (
    Settings,
    ensure_directories,
    find_project_root,
    get_settings,
    load_settings,
)
from src.config.user_preferences import PreferencesManager, UserPreferences
from src.deduplication.deduplicator import DeduplicationEngine
from src.enrichment.geo_enricher import GeoEnricher
from src.enrichment.spatial_cache import SpatialCache
from src.export.local_export import export_csv, export_json
from src.export.sheets_client import SheetsClient
from src.storage.listing_db import ListingDatabase
from src.models.listing import (
    CITY_SYNONYMS,
    COUNTRY_SYNONYMS,
    EnrichedListing,
    GeoEnrichment,
    RentalListing,
)
from src.scrapers.idealista import IdealistaScraper
from src.scrapers.immobiliare import ImmobiliareScraper
from src.scrapers.olx import OlxScraper
from src.scrapers.otodom import OtodomScraper
from src.scrapers.registry import ScraperRegistry
from src.scrapers.sample_loader import SampleListingLoader
from src.scrapers.subito import SubitoScraper
from src.telegram.bot_client import TelegramBotClient
from src.telegram.dispatcher import TelegramDispatcher
from src.telegram.outreach_generator import OutreachGenerator

logger = logging.getLogger("rentsearch.main")


def push_listings_to_tgcloud(
    enriched_listings: Sequence[EnrichedListing],
    ingest_url: Optional[str] = None,
    ingest_secret: Optional[str] = None,
) -> Dict[str, Any]:
    """Optional hook pushing enriched listings to Telegram Serverless ingestListings endpoint."""
    url = (ingest_url if ingest_url is not None else os.getenv("TGCLOUD_INGEST_URL", "")).strip()
    secret = (ingest_secret if ingest_secret is not None else os.getenv("TGCLOUD_INGEST_SECRET", "")).strip()
    if not url or not enriched_listings:
        return {"status": "skipped", "upserted": 0}
    try:
        import requests
        payload_items = []
        for item in enriched_listings:
            row = item.to_export_row(include_transit_duration=True) if hasattr(item, "to_export_row") else item.model_dump()
            if isinstance(row, dict):
                row["photos"] = getattr(item, "photos", [])
                payload_items.append(row)
        resp = requests.post(
            url,
            json={"secret": secret, "items": payload_items},
            timeout=15,
        )
        if resp.ok:
            data = resp.json()
            logger.info("Pushed %d listings to tgcloud ingest endpoint.", len(payload_items))
            return {"status": "ok", "upserted": data.get("upserted", len(payload_items))}
        logger.warning("tgcloud ingest returned HTTP %s: %s", resp.status_code, resp.text[:200])
        return {"status": "error", "http_status": resp.status_code}
    except Exception as exc:
        logger.warning("Failed pushing listings to tgcloud ingest: %s", exc)
        return {"status": "error", "error": str(exc)}


def normalize_city_arg(val: str) -> str:
    """Normalize and validate --city CLI argument supporting multi-portal aliases."""
    raw = (val or "").strip().lower()
    if raw in ("warsaw", "warszawa", "pl", "poland"):
        return "warsaw"
    elif raw in ("venezia", "venice", "mestre", "it", "italy", "venezia (mestre)", "venezia mestre"):
        return "venezia"
    elif raw in ("treviso_mestre", "treviso-mestre", "treviso", "veneto", "tessera", "favaro", "mogliano"):
        return "treviso_mestre"
    elif raw in ("all", "both", ""):
        return "all"
    raise argparse.ArgumentTypeError(
        f"Invalid city '{val}'. Allowed options: 'warsaw', 'venezia', 'treviso_mestre', 'all' (case-insensitive)."
    )


def non_negative_int(val: str) -> int:
    """Validate non-negative integer for --limit argument."""
    try:
        iv = int(val)
        if iv < 0:
            raise ValueError()
        return iv
    except ValueError:
        raise argparse.ArgumentTypeError(f"Limit must be a non-negative integer >= 0, got '{val}'.")


class SecretRedactingFilter(logging.Filter):
    """Redacts sensitive tokens and API keys from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            from src.telegram.bot_daemon import redact_secrets
            if isinstance(record.msg, str):
                record.msg = redact_secrets(record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {
                        k: redact_secrets(v) if isinstance(v, str) else v
                        for k, v in record.args.items()
                    }
                elif isinstance(record.args, tuple):
                    record.args = tuple(
                        redact_secrets(a) if isinstance(a, str) else a
                        for a in record.args
                    )
        except Exception:
            pass
        return True


def setup_logging(verbose: bool = False, debug: bool = False) -> None:
    """Configure console logging level and format with secret redaction."""
    level = logging.DEBUG if debug else (logging.INFO if verbose else logging.INFO)
    log_format = "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s"
    logging.basicConfig(level=level, format=log_format, force=True, stream=sys.stdout)
    redactor = SecretRedactingFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)

    # Silence overly verbose third-party loggers in non-debug mode
    if not debug:
        for noisy_mod in ("urllib3", "google_genai", "httpcore", "httpx"):
            logging.getLogger(noisy_mod).setLevel(logging.WARNING)


def parse_args(args: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Build and parse CLI arguments with complete flag suite."""
    parser = argparse.ArgumentParser(
        prog="RentSearch",
        description="Automated Rental Tracking Production Tool for Warsaw and Venezia.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    # Ingestion Source Mode (mutually exclusive)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--sample",
        action="store_true",
        default=False,
        help="Run offline deterministic sample listing loader (default mode).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Run live web scrapers with stealth headers and anti-bot fallbacks.",
    )

    # City Scoping
    parser.add_argument(
        "--city",
        type=normalize_city_arg,
        default="all",
        help="City to process: 'warsaw', 'venezia', or 'all' (case-insensitive, synonyms supported).",
    )

    # Quantity Limit
    parser.add_argument(
        "--limit",
        type=non_negative_int,
        default=None,
        help="Maximum listings to collect per city (non-negative integer >= 0).",
    )

    # Deduplication and Historical Filtering Controls
    parser.add_argument(
        "--scheduled",
        action="store_true",
        default=False,
        help="Enforce per-user schedule_interval_hours cadence and skip users not yet due.",
    )
    parser.add_argument(
        "--target-chat-id",
        type=str,
        default=None,
        help="Optional user chat_id to run immediately (e.g. triggered on filter save).",
    )
    parser.add_argument(
        "--reset-seen",
        action="store_true",
        default=False,
        help="Atomically reset seen listings database (data/seen_listings.json).",
    )
    parser.add_argument(
        "--force", "--ignore-seen",
        dest="force",
        action="store_true",
        default=False,
        help="Bypass historical deduplication checks while preserving intra-batch deduplication.",
    )

    # AI Analysis Mode (mutually exclusive)
    ai_group = parser.add_mutually_exclusive_group()
    ai_group.add_argument(
        "--no-ai",
        action="store_true",
        default=False,
        help="Skip AI multimodal analysis entirely (AI fields left empty/Not Evaluated).",
    )
    ai_group.add_argument(
        "--mock-ai",
        action="store_true",
        default=False,
        help="Force offline deterministic mock AI analyzer without network calls.",
    )

    # Google Sheets Webhook Sync
    parser.add_argument(
        "--sync-sheets",
        action="store_true",
        default=False,
        help="Trigger Google Sheets synchronization via Apps Script Webhook.",
    )
    parser.add_argument(
        "--no-sync-sheets",
        action="store_true",
        default=False,
        help="Disable automatic Google Sheets synchronization.",
    )
    parser.add_argument(
        "--sheets-url",
        type=str,
        default=None,
        help="Optional override for Google Sheets Webhook URL.",
    )
    parser.add_argument(
        "--test-sheets",
        action="store_true",
        default=False,
        help="Send a test ping row to Google Sheets Webhook to verify connectivity and exit.",
    )

    # Telegram Bot and Mini App Integration
    tg_group = parser.add_mutually_exclusive_group()
    tg_group.add_argument(
        "--telegram",
        action="store_true",
        default=False,
        help="Force enable Telegram listing card dispatching.",
    )
    tg_group.add_argument(
        "--no-telegram",
        action="store_true",
        default=False,
        help="Disable Telegram listing card dispatching.",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        default=False,
        help="Send a test apartment card to Telegram to verify bot delivery and exit.",
    )
    parser.add_argument(
        "--detect-chat-id",
        action="store_true",
        default=False,
        help="Poll Telegram getUpdates to automatically detect your personal chat_id and save to .env.",
    )
    parser.add_argument(
        "--set-menu-button",
        action="store_true",
        default=False,
        help="Set the persistent Telegram Chat Menu Button to open the HTTPS Mini App (app.html) and exit.",
    )
    parser.add_argument(
        "--bot", "--daemon",
        dest="bot",
        action="store_true",
        default=False,
        help="Start continuous Telegram Bot Daemon, background scheduler, and local Mini App server.",
    )
    parser.add_argument(
        "--webapp-url",
        type=str,
        default=None,
        help="Override hosted Telegram Mini App URL (e.g. https://user.github.io/RentSearch).",
    )
    parser.add_argument(
        "--webapp-port",
        type=int,
        default=None,
        help="Override local Mini App server port (e.g. 8081).",
    )
    parser.add_argument(
        "--no-server",
        action="store_true",
        default=False,
        help="Flag to skip starting local HTTP server entirely.",
    )

    # Dry-Run Execution
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Execute pipeline without saving seen listings, writing export files, or posting to Sheets.",
    )

    # Logging Controls
    log_group = parser.add_mutually_exclusive_group()
    log_group.add_argument(
        "-v", "--verbose",
        action="store_true",
        default=False,
        help="Enable verbose info logging.",
    )
    log_group.add_argument(
        "-d", "--debug",
        action="store_true",
        default=False,
        help="Enable detailed debug logging.",
    )

    # Configuration and Storage Overrides
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/settings.yaml"),
        help="Path to YAML settings file.",
    )
    parser.add_argument(
        "--data-dir", "--storage-dir",
        dest="data_dir",
        type=Path,
        default=None,
        help="Path to data directory.",
    )
    parser.add_argument(
        "--output-csv", "--csv-path",
        dest="output_csv",
        type=Path,
        default=None,
        help="Path for local results CSV export.",
    )
    parser.add_argument(
        "--output-json", "--json-path",
        dest="output_json",
        type=Path,
        default=None,
        help="Path for local results JSON export.",
    )
    parser.add_argument(
        "--seen-file", "--seen-path",
        dest="seen_file",
        type=Path,
        default=None,
        help="Path to seen listings JSON database.",
    )

    return parser.parse_args(args)


def format_summary_table(stats: Dict[str, Any]) -> str:
    """Formats an ASCII execution summary table."""
    border = "=" * 80
    sub_border = "-" * 80
    lines = [
        border,
        "                     RentSearch Pipeline Execution Summary                      ",
        border,
        f"  Overall Status:           {stats['status'].upper()}",
        f"  Execution Mode:           {stats['mode'].upper()}",
        f"  Target City:              {stats['city'].upper()}",
        f"  Elapsed Duration:         {stats['elapsed_seconds']:.2f}s",
        sub_border,
        "  STAGE METRICS:",
        f"  1. Ingestion:             {stats['raw_count']} listings collected",
        f"  2. Deduplication:         {stats['duplicates_skipped']} duplicates skipped | {stats['new_count']} new to process",
        f"  3. Geospatial:            {stats['geo_enriched']} listings enriched with commute & hazards",
        f"  4. Multimodal AI:         {stats['ai_analyzed']} listings analyzed ({stats['ai_mode']})",
        f"  5. Local CSV Export:      {stats['csv_path']} ({stats['exported_count']} rows)",
        f"  6. Local JSON Export:     {stats['json_path']} ({stats['exported_count']} records)",
        f"  7. Google Sheets Sync:    {stats['sheets_status'].upper()} ({stats['sheets_synced']} rows synced)",
        f"  8. Telegram Dispatch:     {stats.get('telegram_status', 'Skipped').upper()} ({stats.get('telegram_dispatched', 0)} cards sent)",
        border,
    ]
    return "\n".join(lines)


_SYNTHETIC_TEST_USER_IDS = {
    "555444333",
    "999888777",
    "12345",
    "100",
    "999888",
    "111222",
    "poly_updater",
    "spammer",
    "user_c14",
    "555001",
    "555002",
    "777888",
}


def _is_specific_profile(pref: UserPreferences) -> bool:
    """Return True if user profile specifies any real search constraint (not a blank all/all/all catch-all)."""
    poly = getattr(pref, "boundary_polygon", None) or []
    return bool(
        (pref.city and pref.city.lower() != "all")
        or (pref.deal_type and pref.deal_type.lower() != "all")
        or (pref.property_type and pref.property_type.lower() != "all")
        or pref.max_price is not None
        or (len(poly) >= 3)
    )


def _select_matching_prefs(
    listing_country: str,
    listing_currency: str,
    active_user_prefs: List[UserPreferences],
    cli_city: str = "all",
) -> List[UserPreferences]:
    """
    Pick the user preference profiles governing a listing so an unconfigured catch-all
    profile ('all/all/all', no max_price, no polygon) never bypasses strict region filters.
    """
    if not active_user_prefs:
        return []
    is_italy = (
        str(listing_country or "").strip().lower() in ("italy", "italia", "it")
        or str(listing_currency or "").strip().upper() == "EUR"
    )
    specific_region: List[UserPreferences] = []
    for u_p in active_user_prefs:
        if not _is_specific_profile(u_p):
            continue
        u_city = (u_p.city or "all").strip().lower()
        u_curr = (u_p.currency or "").strip().upper()
        if is_italy:
            if u_city in ("venezia", "treviso_mestre") or (u_city == "all" and u_curr == "EUR"):
                specific_region.append(u_p)
        else:
            if u_city == "warsaw" or (u_city == "all" and u_curr != "EUR"):
                specific_region.append(u_p)
    if specific_region:
        return specific_region
    specific_any = [u_p for u_p in active_user_prefs if _is_specific_profile(u_p)]
    return specific_any or list(active_user_prefs)


def run_pipeline(args: argparse.Namespace) -> Dict[str, Any]:
    """
    Executes the end-to-end integration pipeline with the given parsed arguments.
    Returns a dictionary of execution statistics.
    """
    start_time = time.time()
    setup_logging(verbose=args.verbose, debug=args.debug)

    # 1. Resolve configuration and file paths
    settings = load_settings(config_file=args.config)
    ensure_directories(settings)

    root = settings.project_root

    # Diagnostic & Setup Commands
    if getattr(args, "detect_chat_id", False):
        token = settings.telegram.bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")
        if not token:
            print("\n❌ Error: TELEGRAM_BOT_TOKEN is not configured in .env or config/settings.yaml")
            return {"status": "error", "error": "Missing bot token"}
        print("\n🔍 Polling Telegram updates for bot...")
        print("👉 Please send any message (e.g. /start or 'hi') to your bot in Telegram now!\n")
        try:
            import re
            import requests
            resp = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10)
            data = resp.json()
            if not data.get("ok"):
                print("❌ Telegram API error:", data.get("description"))
                return {"status": "error", "error": data.get("description")}
            results = data.get("result", [])
            if not results:
                print("⏳ No messages received yet. Please open Telegram, find your bot, press START, and re-run:")
                print("   .\\.venv\\Scripts\\python.exe main.py --detect-chat-id\n")
                return {"status": "pending", "chat_id": None}
            last_msg = results[-1].get("message", {})
            chat = last_msg.get("chat", {})
            chat_id = str(chat.get("id"))
            first_name = chat.get("first_name", "")
            username = chat.get("username", "")
            print(f"✅ Found chat! ID: {chat_id} (User: {first_name} @{username})")

            # Save into .env
            env_path = root / ".env"
            if env_path.exists():
                text = env_path.read_text(encoding="utf-8")
                if "TELEGRAM_CHAT_ID=" in text:
                    text = re.sub(r"TELEGRAM_CHAT_ID=.*", f"TELEGRAM_CHAT_ID={chat_id}", text)
                else:
                    text += f"\nTELEGRAM_CHAT_ID={chat_id}\n"
                env_path.write_text(text, encoding="utf-8")
                print("💾 Saved TELEGRAM_CHAT_ID to .env!")
            return {"status": "success", "chat_id": chat_id}
        except Exception as e:
            print("❌ Exception connecting to Telegram:", e)
            return {"status": "error", "error": str(e)}

    if getattr(args, "test_telegram", False):
        tg_webapp_url = getattr(args, "webapp_url", None) or settings.telegram.webapp_url
        if tg_webapp_url:
            tg_webapp_url = tg_webapp_url.strip().rstrip("/")
        bot = TelegramBotClient(
            bot_token=settings.telegram.bot_token,
            chat_id=settings.telegram.chat_id,
            webapp_url=tg_webapp_url,
        )
        print("\n=== Testing Telegram Bot Apartment Card Dispatch ===")
        test_listing = EnrichedListing(
            id="test_tg_demo",
            source="test",
            country="Poland",
            city="Warszawa",
            title="Jasne 2-pokojowe mieszkanie przy Chmielnej, Śródmieście",
            description="Jasne, w pełni umeblowane 2-pokojowe mieszkanie przy ul. Chmielnej.",
            url="https://rentsearch.local/listings/sample_wa_01",
            price_pln=3800.0,
            currency="PLN",
            admin_fee=750.0,
            area_sqm=42.0,
            rooms=2,
            latitude=52.2325,
            longitude=21.0115,
            photos=["https://images.unsplash.com/photo-1502672260266-1c1ef2d93688?w=800"],
            center_dist_km=0.5,
            center_duration_min=1.0,
            supermarket_name="Biedronka (Chmielna)",
            supermarket_walk_min=2.7,
            parks_count=4,
            hazard_flags="None",
            true_monthly_cost=4670.0,
            renovation_grade="Modern",
            pet_policy="Allowed",
            suitability_score=85,
            ai_summary="Warsaw: 2-pokojowy apartament, standard Modern. Koszt miesięczny: 4670 PLN.",
        )
        res = bot.send_listing_card(test_listing)
        if res.get("ok"):
            print("✅ SUCCESS! Test listing card dispatched to Telegram.")
            if res.get("result", {}).get("mock"):
                print("ℹ️ Note: Running in mock mode because TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not configured.")
        else:
            print("❌ FAILED to send to Telegram:", res.get("error"))
        return {"status": "success" if res.get("ok") else "error", "test_telegram": res}

    if getattr(args, "set_menu_button", False):
        tg_webapp_url = getattr(args, "webapp_url", None) or settings.telegram.webapp_url
        bot = TelegramBotClient(
            bot_token=settings.telegram.bot_token,
            chat_id=settings.telegram.chat_id,
            webapp_url=tg_webapp_url,
        )
        res = bot.set_chat_menu_button(webapp_url=tg_webapp_url)
        if res.get("ok"):
            print(f"✅ Telegram Menu Button set successfully for {tg_webapp_url}!")
        else:
            print("❌ Failed setting Telegram Menu Button:", res.get("error"))
        return {"status": "success" if res.get("ok") else "error", "set_menu_button": res}

    if getattr(args, "test_sheets", False):
        webhook_url = args.sheets_url or os.getenv("GOOGLE_SHEETS_WEBHOOK_URL") or settings.sheets.webhook_url
        client = SheetsClient(webhook_url=webhook_url)
        print("\n=== Testing Google Sheets Webhook Connection ===")
        res = client.test_webhook_connection()
        if res.get("ok"):
            print("✅ SUCCESS! Test row was successfully sent to Google Sheets.")
            print("Check tab 'Test Connection' in your spreadsheet.\n")
        else:
            print("❌ FAILED! Could not sync to Google Sheets.")
            print(f"Error details: {res.get('error')}")
            print("👉 To set up Google Sheets:")
            print("   1. In your Google Sheet, open Extensions > Apps Script.")
            print("   2. Paste code from 'google_apps_script/code.gs'.")
            print("   3. Deploy as Web App (Access: 'Anyone').")
            print("   4. Put the URL in .env as GOOGLE_SHEETS_WEBHOOK_URL=...\n")
        return {"status": "success" if res.get("ok") else "error", "test_sheets": res}

    if getattr(args, "bot", False):
        from src.telegram.server import MiniAppServer
        from src.telegram.bot_daemon import BotDaemon

        webapp_url = getattr(args, "webapp_url", None) or settings.telegram.webapp_url
        if webapp_url:
            webapp_url = webapp_url.strip().rstrip("/")
        no_server = getattr(args, "no_server", False)
        server: Optional[MiniAppServer] = None
        local_url: Optional[str] = None

        if no_server:
            logger.info("Zero-server mode active (--no-server passed); skipping local MiniAppServer")
        else:
            cli_port = getattr(args, "webapp_port", None)
            port = cli_port if cli_port is not None else (settings.telegram.webapp_port if settings.telegram.webapp_port is not None else 8080)
            server = MiniAppServer(port=port, auto_fallback=True)
            local_url = server.start()
            if not webapp_url:
                webapp_url = local_url.strip().rstrip("/") if local_url else local_url

        print("\n" + "=" * 70)
        print("🤖 RENTSEARCH TELEGRAM BOT & MINI APP DAEMON")
        print("=" * 70)
        if server is not None and local_url:
            print(f"📱 Mini App Local Server: {local_url}")
            print(f"   (Settings URL: {local_url}/settings.html)")
        else:
            print("📱 Mini App Local Server: Skipped (Zero-Server Mode)")
        print(f"🔗 Configured WebApp URL: {webapp_url or 'None'}")
        print(f"💬 Bot Token: {'Configured ✅' if settings.telegram.bot_token else 'Missing ❌'}")
        print(f"👤 Target Chat ID: {settings.telegram.chat_id or 'Auto-detecting'}")
        print("⏱️ Scheduler: Active (running automated scans in background)")
        print("👉 Press Ctrl+C at any time to gracefully stop the daemon.\n")

        db_candidate = (
            getattr(args, "db_path", None)
            or os.getenv("RENTSEARCH_DB_PATH")
            or getattr(settings.general, "listing_db_path", None)
            or "data/rentsearch.db"
        )
        listing_db = ListingDatabase(db_path=str(db_candidate))

        bot_client = TelegramBotClient(
            bot_token=settings.telegram.bot_token,
            chat_id=settings.telegram.chat_id,
            webapp_url=webapp_url,
        )
        daemon = BotDaemon(
            bot_client=bot_client,
            webapp_url=webapp_url,
            listing_db=listing_db,
            admin_chat_id=settings.telegram.chat_id,
            notify_admin_on_pending=True,
        )
        daemon.ensure_admin_active(settings.telegram.chat_id)

        def _signal_handler(sig, frame):
            print("\n🛑 Shutting down Telegram Bot Daemon & Server...")
            daemon.stop()
            if server is not None:
                server.stop()
            sys.exit(0)

        try:
            signal.signal(signal.SIGINT, _signal_handler)
            signal.signal(signal.SIGTERM, _signal_handler)
        except (ValueError, AttributeError):
            pass

        try:
            daemon.start(blocking=True)
        except KeyboardInterrupt:
            daemon.stop()
            if server is not None:
                server.stop()
        return {"status": "stopped"}

    # Resolve paths with CLI precedence > Env vars > Settings defaults
    data_dir_candidate = (
        args.data_dir
        or os.getenv("RENTSEARCH_DATA_DIR")
        or os.getenv("STORAGE_DIR")
        or os.getenv("DATA_DIR")
        or settings.general.storage_dir
    )
    data_dir = Path(data_dir_candidate).resolve()

    seen_file_candidate = (
        args.seen_file
        or os.getenv("SEEN_LISTINGS_PATH")
        or settings.general.seen_listings_file
    )
    seen_file = Path(seen_file_candidate).resolve()

    output_csv_candidate = (
        args.output_csv
        or os.getenv("RESULTS_CSV_PATH")
        or settings.general.results_csv
    )
    output_csv = Path(output_csv_candidate).resolve()

    output_json_candidate = (
        args.output_json
        or os.getenv("RESULTS_JSON_PATH")
        or settings.general.results_json
    )
    output_json = Path(output_json_candidate).resolve()

    spatial_cache_candidate = (
        os.getenv("SPATIAL_CACHE_PATH")
        or settings.general.spatial_cache_db
    )
    spatial_cache_path = Path(spatial_cache_candidate).resolve()

    # Determine execution mode: default to sample mode unless --live is passed
    is_live = bool(getattr(args, "live", False))
    mode_label = "Live Scrapers" if is_live else "Offline Sample Data"
    if args.dry_run:
        mode_label += " (Dry Run)"

    city = args.city
    limit = args.limit

    logger.info("Starting RentSearch Pipeline in [%s] mode for city [%s]...", mode_label, city)

    db_candidate = (
        os.getenv("RENTSEARCH_DB_PATH")
        or getattr(settings.general, "listing_db_path", None)
        or (data_dir / "rentsearch.db")
    )
    db_path = Path(db_candidate).resolve()
    listing_db = ListingDatabase(db_path=str(db_path))

    deduplicator = DeduplicationEngine(storage_path=str(seen_file), db=listing_db)

    # Handle --reset-seen flag
    if args.reset_seen:
        deduplicator.reset(save=True)
        logger.info("Successfully reset seen listings store at %s.", seen_file)
        if not args.sample and not is_live:
            elapsed = time.time() - start_time
            stats = {
                "status": "success",
                "mode": "Reset Seen",
                "city": city,
                "elapsed_seconds": elapsed,
                "raw_count": 0,
                "duplicates_skipped": 0,
                "new_count": 0,
                "geo_enriched": 0,
                "ai_analyzed": 0,
                "ai_mode": "N/A",
                "exported_count": 0,
                "csv_path": str(output_csv),
                "json_path": str(output_json),
                "sheets_status": "Skipped",
                "sheets_synced": 0,
                "seen_file": str(seen_file),
                "db_path": str(db_path),
            }
            print(format_summary_table(stats))
            return stats

    # 1.5 Load Cloud / Local User Preferences BEFORE Live Scrapers (multi-user + single-user fallback)
    active_prefs: Optional[UserPreferences] = None
    active_user_prefs: List[UserPreferences] = []
    prefs_path = data_dir / "user_preferences.json"
    prefs_mgr = PreferencesManager(storage_path=prefs_path)
    webhook_url = args.sheets_url or os.getenv("GOOGLE_SHEETS_WEBHOOK_URL") or settings.sheets.webhook_url
    if not getattr(args, "sample", False):
        sheets_reader = SheetsClient(webhook_url=webhook_url) if webhook_url else None
        if sheets_reader is not None:
            for cloud_item in sheets_reader.pull_all_preferences():
                u_cid = str(cloud_item.get("chat_id") or "").strip()
                if u_cid and u_cid not in _SYNTHETIC_TEST_USER_IDS:
                    u_obj = prefs_mgr.update_from_webapp_payload(u_cid, cloud_item)
                    active_user_prefs.append(u_obj)
            if not active_user_prefs and settings.telegram.chat_id:
                cloud_prefs = sheets_reader.pull_preferences(settings.telegram.chat_id)
                if cloud_prefs:
                    u_obj = prefs_mgr.update_from_webapp_payload(settings.telegram.chat_id, cloud_prefs)
                    active_user_prefs.append(u_obj)
        if not active_user_prefs:
            local_map = prefs_mgr.load_all()
            onboarded_locals = [
                p for p in local_map.values()
                if p.is_onboarded and str(p.chat_id).strip() not in _SYNTHETIC_TEST_USER_IDS
            ]
            if onboarded_locals:
                active_user_prefs.extend(onboarded_locals)
            elif settings.telegram.chat_id:
                local_prefs = prefs_mgr.get_user_preferences(settings.telegram.chat_id)
                if local_prefs.is_onboarded:
                    active_user_prefs.append(local_prefs)

        if active_user_prefs:
            admin_cid = str(settings.telegram.chat_id or "").strip()
            active_prefs = next((p for p in active_user_prefs if str(p.chat_id) == admin_cid), active_user_prefs[0])
            logger.info(
                "Loaded %d active user preference profile(s) (primary city=%s, deal=%s, prop=%s).",
                len(active_user_prefs),
                active_prefs.city,
                active_prefs.deal_type,
                active_prefs.property_type,
            )

        target_cid = str(getattr(args, "target_chat_id", None) or "").strip()
        if target_cid:
            matched_users = [p for p in active_user_prefs if str(p.chat_id).strip() == target_cid]
            if matched_users:
                active_user_prefs = matched_users
                active_prefs = matched_users[0]
                logger.info(
                    "Focused scan on target_chat_id=%s (city=%s, deal=%s, prop=%s, interval=%sh).",
                    target_cid,
                    active_prefs.city,
                    active_prefs.deal_type,
                    active_prefs.property_type,
                    active_prefs.schedule_interval_hours,
                )
        elif getattr(args, "scheduled", False):
            now_utc = datetime.now(timezone.utc)
            due_users = [u_p for u_p in active_user_prefs if u_p.is_due_for_scheduled_scan(now_utc)]
            if not due_users:
                logger.info(
                    "No users are due for a scheduled scan right now (respecting per-user schedule_interval_hours). Exiting cleanly."
                )
                try:
                    listing_db.close()
                except Exception:
                    pass
                return {
                    "status": "skipped_not_due",
                    "mode": mode_label,
                    "city": city,
                    "elapsed_seconds": time.time() - start_time,
                    "raw_count": 0,
                    "duplicates_skipped": 0,
                    "new_count": 0,
                    "geo_enriched": 0,
                    "ai_analyzed": 0,
                    "ai_mode": "Skipped (Not Due)",
                    "exported_count": 0,
                    "csv_path": str(output_csv),
                    "json_path": str(output_json),
                    "sheets_status": "Skipped",
                    "sheets_synced": 0,
                    "telegram_status": "Skipped",
                    "telegram_dispatched": 0,
                    "seen_file": str(seen_file),
                    "db_path": str(db_path),
                }
            active_user_prefs = due_users
            active_prefs = active_user_prefs[0]
            logger.info(
                "%d user profile(s) are due for scheduled scan this hour.",
                len(active_user_prefs),
            )

    scrape_deal_type = active_prefs.deal_type if active_prefs else "rent"
    scrape_property_type = active_prefs.property_type if active_prefs else "apartment"

    # 2. Ingestion Stage
    raw_listings: List[RentalListing] = []
    if limit == 0:
        logger.info("Limit is 0; skipping listing collection.")
    elif not is_live:
        # Locate sample directory: use data_dir if sample file exists there, else project root's data
        sample_dir = data_dir if (data_dir / "sample_listings_warsaw.json").exists() else (root / "data")
        loader = SampleListingLoader(data_dir=sample_dir)
        if "WARSAW_SAMPLE_PATH" in os.environ:
            loader.warsaw_file = Path(os.environ["WARSAW_SAMPLE_PATH"]).resolve()
        if "VENEZIA_SAMPLE_PATH" in os.environ:
            loader.venezia_file = Path(os.environ["VENEZIA_SAMPLE_PATH"]).resolve()

        if city in ("warsaw", "all"):
            raw_listings.extend(loader.load_warsaw(limit=limit))
        if city in ("venezia", "treviso_mestre", "all"):
            raw_listings.extend(loader.load_venezia(limit=limit))
    else:
        # Live scraping parameterized across active user search profiles (or primary defaults)
        scrape_jobs: List[tuple[str, str, str, Optional[float]]] = []
        seen_jobs = set()
        effective_user_prefs = [
            u_p for u_p in active_user_prefs
            if _is_specific_profile(u_p) or not any(_is_specific_profile(other) for other in active_user_prefs)
        ] if active_user_prefs else []
        if effective_user_prefs:
            for u_p in effective_user_prefs:
                u_city = (u_p.city or "all").lower()
                eff_max = (
                    float(u_p.max_price) * (1.0 + max(0.0, float(u_p.negotiation_buffer_pct or 0.0)) / 100.0)
                    if u_p.max_price is not None
                    else None
                )
                target_buckets: List[str] = []
                if city == "warsaw":
                    if u_city in ("warsaw", "all"):
                        target_buckets = ["warsaw"]
                elif city in ("venezia", "treviso_mestre"):
                    if u_city in ("venezia", "treviso_mestre", "all"):
                        target_buckets = [city if city == "treviso_mestre" else u_city]
                        if target_buckets == ["all"]:
                            target_buckets = [city]
                else:
                    if u_city == "all":
                        target_buckets = ["warsaw", "venezia"]
                    elif u_city in ("warsaw", "venezia", "treviso_mestre"):
                        target_buckets = [u_city]
                for tb in target_buckets:
                    jkey = (tb, u_p.deal_type, u_p.property_type, round(eff_max, 0) if eff_max else None)
                    if jkey not in seen_jobs:
                        seen_jobs.add(jkey)
                        scrape_jobs.append(jkey)

        if not scrape_jobs:
            default_buckets = ["warsaw", "venezia"] if city == "all" else [city]
            for tb in default_buckets:
                scrape_jobs.append((tb, scrape_deal_type, scrape_property_type, None))

        collected_by_cid: Dict[str, RentalListing] = {}
        need_warsaw_fallback = False
        need_venezia_fallback = False
        warsaw_any_scraped = False
        venezia_any_scraped = False

        for j_city, j_deal, j_prop, j_max_price in scrape_jobs:
            if j_city == "warsaw":
                need_warsaw_fallback = True
                logger.info("Invoking Warsaw live scrapers (Otodom & OLX) [deal=%s, prop=%s]...", j_deal, j_prop)
                otodom = OtodomScraper(timeout=15, fallback_enabled=False)
                olx = OlxScraper(timeout=15, fallback_enabled=False)
                for s_obj, s_label in ((otodom, "Otodom"), (olx, "OLX")):
                    try:
                        for item in s_obj.fetch_listings(
                            limit=limit or 10,
                            deal_type=j_deal,
                            property_type=j_prop,
                            max_price=j_max_price,
                        ):
                            collected_by_cid[item.composite_id] = item
                            warsaw_any_scraped = True
                    except Exception as exc:
                        logger.warning("%s scraper failed: %s", s_label, exc)
            elif j_city in ("venezia", "treviso_mestre"):
                need_venezia_fallback = True
                logger.info(
                    "Invoking Italy (%s) live scrapers (Subito, Immobiliare & Idealista) [deal=%s, prop=%s, max=%s]...",
                    j_city,
                    j_deal,
                    j_prop,
                    j_max_price,
                )
                subito = SubitoScraper(timeout=15, fallback_enabled=False)
                immo = ImmobiliareScraper(timeout=15, fallback_enabled=False)
                idea = IdealistaScraper(timeout=15, fallback_enabled=False)
                italy_limit = max(limit or 10, 25) if j_city == "treviso_mestre" else (limit or 10)
                for s_obj, s_label in ((subito, "Subito"), (immo, "Immobiliare"), (idea, "Idealista")):
                    try:
                        for item in s_obj.fetch_listings(
                            city=j_city,
                            limit=italy_limit,
                            deal_type=j_deal,
                            property_type=j_prop,
                            max_price=j_max_price,
                        ):
                            collected_by_cid[item.composite_id] = item
                            venezia_any_scraped = True
                    except Exception as exc:
                        logger.warning("%s scraper failed: %s", s_label, exc)

        if need_warsaw_fallback and not warsaw_any_scraped:
            logger.warning(
                "All live scrapers for Warsaw yielded 0 listings. Gracefully falling back to sample listings for Warsaw."
            )
            sample_dir = data_dir if (data_dir / "sample_listings_warsaw.json").exists() else (root / "data")
            loader = SampleListingLoader(data_dir=sample_dir)
            if "WARSAW_SAMPLE_PATH" in os.environ:
                loader.warsaw_file = Path(os.environ["WARSAW_SAMPLE_PATH"]).resolve()
            for item in loader.load_warsaw(limit=limit):
                collected_by_cid[item.composite_id] = item

        if need_venezia_fallback and not venezia_any_scraped:
            logger.warning(
                "All live scrapers for Venezia/Veneto yielded 0 listings. Gracefully falling back to sample listings for Venezia."
            )
            sample_dir = data_dir if (data_dir / "sample_listings_venezia.json").exists() else (root / "data")
            loader = SampleListingLoader(data_dir=sample_dir)
            if "VENEZIA_SAMPLE_PATH" in os.environ:
                loader.venezia_file = Path(os.environ["VENEZIA_SAMPLE_PATH"]).resolve()
            for item in loader.load_venezia(limit=limit):
                collected_by_cid[item.composite_id] = item

        raw_listings.extend(collected_by_cid.values())

        # Dynamic invocation for any newly configured countries in settings.yaml
        for c_key, c_conf in settings.countries.items():
            if c_key in ("poland", "italy"):
                continue
            if city in (c_conf.city.lower(), c_key.lower(), "all"):
                logger.info("Invoking dynamic live scrapers for %s (%s)...", c_conf.city, c_conf.country_code)
                dyn_scrapers = ScraperRegistry.get_scrapers_for_country(c_conf.country_code)
                for s in dyn_scrapers:
                    try:
                        raw_listings.extend(
                            s.fetch_listings(
                                limit=limit or 10,
                                deal_type=scrape_deal_type,
                                property_type=scrape_property_type,
                            )
                        )
                    except Exception as exc:
                        logger.warning("Dynamic scraper '%s' failed: %s", s.name, exc)

    raw_count = len(raw_listings)
    logger.info("Ingestion completed: %d raw listings collected.", raw_count)

    # 3. Deduplication Stage
    ignore_hist = bool(getattr(args, "force", False))
    if not ignore_hist and getattr(args, "target_chat_id", None) and active_prefs is not None:
        if not active_prefs.last_scan_at or (
            active_prefs.updated_at and active_prefs.updated_at > active_prefs.last_scan_at
        ):
            ignore_hist = True
            logger.info(
                "Filter was just updated for user %s; bypassing historical seen cache to deliver matching results immediately.",
                active_prefs.chat_id,
            )
    new_listings: List[RentalListing] = deduplicator.filter_new(
        raw_listings,
        auto_mark=False,
        ignore_historical=ignore_hist,
    )
    new_count = len(new_listings)
    duplicates_skipped = raw_count - new_count
    logger.info(
        "Deduplication completed: %d duplicates skipped, %d new listings identified.",
        duplicates_skipped,
        new_count,
    )
    if new_count == 0:
        if raw_count > 0:
            logger.info(
                "All %d collected listings were already seen in %s. Downstream enrichment skipped. (Tip: Use --force or --reset-seen to re-process existing listings).",
                raw_count,
                seen_file,
            )
        else:
            logger.info("0 new listings to process. Downstream enrichment skipped.")

    # 3.5 Strict Pre-Filter (BEFORE Geo & AI to save free quota; keeps items matching >=1 relevant profile)
    if active_user_prefs and new_count > 0:
        kept_pre: List[RentalListing] = []
        cli_city = getattr(args, "city", "all")
        for listing in new_listings:
            check_dict = listing.model_dump()
            target_prefs = _select_matching_prefs(listing.country, listing.currency, active_user_prefs, cli_city)
            matched_any = False
            for u_p in target_prefs:
                if cli_city and cli_city.lower() != "all" and len(target_prefs) == 1 and (u_p.city or "").lower() not in ("treviso_mestre",):
                    orig_city = u_p.city
                    u_p.city = "all"
                    ok = u_p.matches_pre_filter(check_dict, strict=True)
                    u_p.city = orig_city
                else:
                    ok = u_p.matches_pre_filter(check_dict, strict=True)
                if ok:
                    matched_any = True
                    break
            if matched_any:
                kept_pre.append(listing)
        dropped_pre = new_count - len(kept_pre)
        if dropped_pre > 0:
            logger.info(
                "Strict pre-filter dropped %d/%d listings before Geo/AI (preserving tokens).",
                dropped_pre,
                new_count,
            )
        new_listings = kept_pre
        new_count = len(new_listings)

    # 4. Geospatial Enrichment Stage
    geo_enriched_count = 0
    geo_results = []
    if new_count > 0:
        cache = SpatialCache(db_path=str(spatial_cache_path))
        geo_enricher = GeoEnricher(cache=cache)
        logger.info("Enriching %d listings with geospatial context & hazard detection...", new_count)

        def _enrich_single(listing: RentalListing) -> Optional[GeoEnrichment]:
            try:
                if active_prefs and active_prefs.commute_target_lat is not None and active_prefs.commute_target_lon is not None:
                    return geo_enricher.enrich_listing(
                        listing,
                        dest_lat=active_prefs.commute_target_lat,
                        dest_lon=active_prefs.commute_target_lon,
                    )
                return geo_enricher.enrich_listing(listing)
            except Exception as exc:
                logger.warning("Geo enrichment failed for listing %s: %s", getattr(listing, "id", "?"), exc)
                return None

        workers = min(5, len(new_listings))
        if workers <= 1:
            geo_results = [_enrich_single(item) for item in new_listings]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                geo_results = list(executor.map(_enrich_single, new_listings))

        geo_enriched_count = sum(1 for r in geo_results if r is not None)
    else:
        logger.info("Zero new listings to enrich. Skipping geospatial and AI analysis.")

    # 4.5 Post-Geo Filter (commute / supermarket walk limits BEFORE AI)
    if active_user_prefs and new_count > 0:
        kept_listings: List[RentalListing] = []
        kept_geo: List[Optional[GeoEnrichment]] = []
        cli_city = getattr(args, "city", "all")
        for idx, listing in enumerate(new_listings):
            geo_ctx = geo_results[idx] if idx < len(geo_results) else None
            target_prefs = _select_matching_prefs(listing.country, listing.currency, active_user_prefs, cli_city)
            if any(u_p.matches_post_geo_filter(geo_ctx) for u_p in target_prefs):
                kept_listings.append(listing)
                kept_geo.append(geo_ctx)
        dropped_geo = new_count - len(kept_listings)
        if dropped_geo > 0:
            logger.info(
                "Post-geo filter dropped %d/%d listings exceeding commute/supermarket limits before AI.",
                dropped_geo,
                new_count,
            )
        new_listings = kept_listings
        geo_results = kept_geo
        new_count = len(new_listings)

    # 5. Multimodal AI Analysis Stage
    ai_mode_desc = "Skipped (--no-ai)"
    ai_analyzed_count = 0
    ai_results = []

    if new_count > 0:
        if args.no_ai:
            ai_results = [None] * new_count
        else:
            has_free_ai = any(
                os.getenv(k, "").strip()
                for k in ("GEMINI_API_KEYS", "OPENROUTER_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY")
            )
            is_mock_ai = getattr(args, "mock_ai", False) or settings.ai.mock_ai or ((not settings.ai.is_live_available) and (not has_free_ai))
            ai_mode_desc = "Deterministic Mock AI" if is_mock_ai else "Gemini Flash + Free Vision Fallback"
            logger.info("Running AI multimodal analysis (%s)...", ai_mode_desc)
            try:
                max_ai_imgs = max(1, min(6, int(os.getenv("AI_MAX_IMAGES", "2"))))
            except ValueError:
                max_ai_imgs = 2
            analyzer = AIAnalyzer(mock=is_mock_ai, fallback_on_error=True, max_images=max_ai_imgs)

            for listing in new_listings:
                try:
                    ai_ctx = analyzer.analyze_listing(listing)
                    ai_results.append(ai_ctx)
                    ai_analyzed_count += 1
                except Exception as exc:
                    logger.warning("AI analysis failed for listing %s: %s", listing.id, exc)
                    ai_results.append(None)

            if active_prefs and ai_analyzed_count > 0:
                today_utc = datetime.now(timezone.utc).date().isoformat()
                if active_prefs.daily_ai_reset_date != today_utc:
                    active_prefs.daily_ai_calls = 0
                    active_prefs.daily_ai_reset_date = today_utc
                active_prefs.daily_ai_calls += ai_analyzed_count
                prefs_mgr.save_user_preferences(active_prefs)

    # 5.5 Post-AI Filter (pets_required, condition_filter, exclude occupied/nuda proprieta/auctions)
    if active_user_prefs and new_count > 0:
        kept_l: List[RentalListing] = []
        kept_g: List[Optional[GeoEnrichment]] = []
        kept_a: List[Any] = []
        cli_city = getattr(args, "city", "all")
        for idx, listing in enumerate(new_listings):
            g_ctx = geo_results[idx] if idx < len(geo_results) else None
            a_ctx = ai_results[idx] if idx < len(ai_results) else None
            target_prefs = _select_matching_prefs(listing.country, listing.currency, active_user_prefs, cli_city)
            if any(u_p.matches_post_ai_filter(listing, a_ctx) for u_p in target_prefs):
                kept_l.append(listing)
                kept_g.append(g_ctx)
                kept_a.append(a_ctx)
        dropped_post_ai = new_count - len(kept_l)
        if dropped_post_ai > 0:
            logger.info("Post-AI filter dropped %d/%d listings not matching user condition/pets/legal rules.", dropped_post_ai, new_count)
        new_listings = kept_l
        geo_results = kept_g
        ai_results = kept_a
        new_count = len(new_listings)

    # Assemble EnrichedListings
    enriched_listings: List[EnrichedListing] = []
    for idx, listing in enumerate(new_listings):
        enriched_listings.append(
            EnrichedListing(
                **listing.model_dump(),
                geo=geo_results[idx] if idx < len(geo_results) else None,
                ai=ai_results[idx] if idx < len(ai_results) else None,
                processed_at=datetime.now(timezone.utc),
            )
        )

    # 6. Deduplication Commit Stage (Idempotent)
    if not args.dry_run and new_count > 0:
        for listing in new_listings:
            deduplicator.mark_seen(listing)
        deduplicator.save()
        logger.info("Committed %d new listings to %s.", new_count, seen_file)

        # Commit enriched listings to SQLite ListingDatabase
        try:
            for enriched in enriched_listings:
                listing_db.upsert_listing(enriched, state="new")
            logger.info("Committed %d listings to SQLite database at %s.", len(enriched_listings), db_path)
        except Exception as exc:
            logger.warning("Failed committing listings to ListingDatabase at %s: %s", db_path, exc)
    elif args.dry_run:
        logger.info("[Dry Run] Skipped persisting seen listings to disk and SQLite.")

    # 7. Local Export Stage
    exported_count = len(enriched_listings)
    if not args.dry_run:
        if new_count > 0 or not output_csv.exists():
            export_csv(enriched_listings, file_path=output_csv)
        if new_count > 0 or not output_json.exists():
            export_json(enriched_listings, file_path=output_json)
        logger.info(
            "Local exports verified at %s and %s (%d records).",
            output_csv,
            output_json,
            exported_count,
        )
    else:
        logger.info("[Dry Run] Skipped writing CSV and JSON export files.")

    # 8. Google Sheets Synchronization Stage
    sheets_synced = 0
    sheets_status = "Skipped"
    should_sync_sheets = (
        args.sync_sheets
        or (not args.sample and settings.sheets.auto_sync and bool(webhook_url) and not getattr(args, "no_sync_sheets", False))
    )

    if should_sync_sheets:
        if args.dry_run:
            sheets_status = "Dry Run (Skipped)"
            logger.info("[Dry Run] Skipped Google Sheets synchronization.")
        else:
            logger.info("Synchronizing %d listings to Google Sheets...", exported_count)
            client = SheetsClient(webhook_url=webhook_url)
            sync_res = client.sync(enriched_listings)
            sheets_status = sync_res.get("status", "unknown")
            sheets_synced = sync_res.get("total_synced", 0)
            logger.info("Google Sheets sync completed with status '%s' (%d rows).", sheets_status, sheets_synced)

    # 9. Telegram Dispatch Stage
    tg_dispatched = 0
    tg_status = "Skipped"
    should_send_tg = (
        getattr(args, "telegram", False)
        or (not args.sample and settings.telegram.auto_send and settings.telegram.is_configured and not getattr(args, "no_telegram", False))
    )

    if should_send_tg:
        if args.dry_run:
            tg_status = "Dry Run (Skipped)"
            logger.info("[Dry Run] Skipped Telegram dispatch.")
        elif new_count > 0:
            logger.info("Dispatching qualified listings to Telegram...")
            tg_webapp_url = getattr(args, "webapp_url", None) or settings.telegram.webapp_url
            if tg_webapp_url:
                tg_webapp_url = tg_webapp_url.strip().rstrip("/")
            if len(active_user_prefs) >= 1:
                total_dispatched = 0
                for u_p in active_user_prefs:
                    user_items = [
                        el
                        for el in enriched_listings
                        if u_p.matches_pre_filter(el.model_dump(), strict=True)
                        and u_p.matches_post_geo_filter(el.geo)
                        and u_p.matches_post_ai_filter(el, el.ai)
                    ]
                    if not user_items:
                        continue
                    u_client = TelegramBotClient(
                        bot_token=settings.telegram.bot_token,
                        chat_id=str(u_p.chat_id),
                        webapp_url=tg_webapp_url,
                    )
                    u_disp = TelegramDispatcher(
                        bot_client=u_client,
                        min_score=settings.telegram.min_score,
                    )
                    u_res = u_disp.dispatch(user_items)
                    total_dispatched += int(u_res.get("dispatched", 0) or 0)
                tg_dispatched = total_dispatched
                tg_status = "success"
                logger.info("User-scoped Telegram dispatch completed: %d total cards sent across %d users.", tg_dispatched, len(active_user_prefs))
            else:
                bot_client = TelegramBotClient(
                    bot_token=settings.telegram.bot_token,
                    chat_id=settings.telegram.chat_id,
                    webapp_url=tg_webapp_url,
                )
                dispatcher = TelegramDispatcher(
                    bot_client=bot_client,
                    min_score=settings.telegram.min_score,
                )
                tg_res = dispatcher.dispatch(enriched_listings)
                tg_dispatched = tg_res.get("dispatched", 0)
                tg_status = tg_res.get("status", "success")
                logger.info("Telegram dispatch completed: %d cards sent.", tg_dispatched)

    # 10. Optional Telegram Serverless (tgcloud) Ingest Push
    if not args.dry_run and new_count > 0:
        push_listings_to_tgcloud(enriched_listings)

    # 11. Stamp per-user last_scan_at so scheduled hourly runs respect each user's interval
    if not args.dry_run and not getattr(args, "sample", False) and active_user_prefs:
        scan_stamp = datetime.now(timezone.utc).isoformat()
        for u_p in active_user_prefs:
            try:
                u_p.last_scan_at = scan_stamp
                prefs_mgr.save_user_preferences(u_p)
            except Exception as exc:
                logger.debug("Failed updating last_scan_at for %s: %s", u_p.chat_id, exc)

    elapsed = time.time() - start_time

    stats = {
        "status": "success",
        "mode": mode_label,
        "city": city,
        "elapsed_seconds": elapsed,
        "raw_count": raw_count,
        "duplicates_skipped": duplicates_skipped,
        "new_count": new_count,
        "geo_enriched": geo_enriched_count,
        "ai_analyzed": ai_analyzed_count,
        "ai_mode": ai_mode_desc,
        "exported_count": exported_count,
        "csv_path": str(output_csv),
        "json_path": str(output_json),
        "sheets_status": sheets_status,
        "sheets_synced": sheets_synced,
        "telegram_status": tg_status,
        "telegram_dispatched": tg_dispatched,
        "seen_file": str(seen_file),
        "db_path": str(db_path),
    }

    # Print summary table to console
    print(format_summary_table(stats))

    return stats


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Main CLI entry point returning standard process exit codes."""
    try:
        args = parse_args(argv)
        run_pipeline(args)
        return 0
    except KeyboardInterrupt:
        logger.warning("\nPipeline execution cancelled by user.")
        return 130
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    except Exception as exc:
        logger.critical("Fatal error during pipeline execution: %s", exc, exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
