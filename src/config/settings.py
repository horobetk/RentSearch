"""
Unified Configuration Management and Settings Loader for RentSearch.
Provides:
- Robust root-anchored path resolution (space-safe, Windows-safe)
- YAML configuration loading with comprehensive fallback
- Strict environment variable merging (.env and os.environ)
- Directory lifecycle initialization (data/, logs/, cache/)
- Singleton accessor with reload support
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import dotenv
from pydantic import BaseModel, Field

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore

logger = logging.getLogger("rentsearch.config")

# Known placeholder values for API keys and URLs
PLACEHOLDER_STRINGS = {
    "",
    "your_gemini_api_key_here",
    "your_sheets_webhook_here",
    "YOUR_DEPLOYMENT_ID",
    "none",
    "todo",
    "replace_me",
}

DEFAULT_SETTINGS_DICT: Dict[str, Any] = {
    "general": {
        "storage_dir": "data",
        "cache_dir": "data/cache",
        "logs_dir": "logs",
        "seen_listings_file": "data/seen_listings.json",
        "results_csv": "data/results.csv",
        "results_json": "data/results.json",
        "spatial_cache_db": "data/cache/geospatial_cache.db",
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
    },
    "countries": {
        "poland": {
            "country_code": "pl",
            "city": "Warszawa",
            "sheet_tab": "Poland (Warszawa)",
            "currency": "PLN",
            "center_coordinates": {"lat": 52.231958, "lon": 21.006725},
            "alt_center_coordinates": None,
            "supermarkets": ["Biedronka", "Lidl", "Dino", "Carrefour", "Auchan", "Żabka"],
            "hazards": {
                "wastewater_plant_warning_meters": 1500,
                "industrial_warning_meters": 500,
                "motorway_warning_meters": 250,
                "railway_warning_meters": 150,
            },
            "amenities": {
                "park_search_radius_meters": 800,
                "school_search_radius_meters": 600,
                "transit_search_radius_meters": 1000,
            },
        },
        "italy": {
            "country_code": "it",
            "city": "Venezia (Mestre)",
            "sheet_tab": "Italy (Venezia)",
            "currency": "EUR",
            "center_coordinates": {"lat": 45.492500, "lon": 12.242200},
            "alt_center_coordinates": {
                "name": "Piazzale Roma (Venezia Island)",
                "lat": 45.441900,
                "lon": 12.319700,
            },
            "supermarkets": ["Conad", "Coop", "Esselunga", "Pam", "Despar", "Eurospin"],
            "hazards": {
                "wastewater_plant_warning_meters": 1500,
                "industrial_warning_meters": 600,
                "motorway_warning_meters": 250,
                "railway_warning_meters": 150,
            },
            "amenities": {
                "park_search_radius_meters": 800,
                "school_search_radius_meters": 600,
                "transit_search_radius_meters": 1000,
            },
        },
    },
    "ai": {
        "model_name": "gemini-2.5-flash",
        "max_images_to_analyze": 4,
        "temperature": 0.2,
        "rate_limit_rpm": 14,
    },
    "sheets": {
        "webhook_url": "",
        "auto_sync": True,
        "timeout_sec": 15.0,
        "max_retries": 3,
        "backoff_factor": 1.0,
    },
    "tenant_profile": {
        "name": "Kirill",
        "people_count": 1,
        "has_pets": False,
        "move_in_date": "w najbliższym czasie / il prima possibile",
    },
    "telegram": {
        "bot_token": "",
        "chat_id": "",
        "webapp_url": "",
        "webapp_port": None,
        "min_score": 60,
        "auto_send": True,
    },
}


def parse_bool_env(val: Optional[str], default: bool = False) -> bool:
    """Safely parse boolean value from environment variable string."""
    if val is None:
        return default
    v = str(val).strip().lower()
    if v in ("true", "1", "yes", "y", "t", "on"):
        return True
    if v in ("false", "0", "no", "n", "f", "off", ""):
        return False
    return default


def find_project_root() -> Path:
    """
    Locates the project root directory reliably across Windows and POSIX.
    Checks:
    1. RENTSEARCH_ROOT environment variable
    2. Ascending search from current file for 'config/settings.yaml' or 'requirements.txt'
    3. Current working directory
    """
    env_root = os.getenv("RENTSEARCH_ROOT")
    if env_root:
        p = Path(env_root).resolve()
        if p.is_dir():
            return p

    current = Path(__file__).resolve().parent
    for candidate in [current] + list(current.parents):
        if (candidate / "config" / "settings.yaml").exists() or (candidate / "requirements.txt").exists():
            return candidate.resolve()

    return Path.cwd().resolve()


def resolve_to_root(path_val: Union[str, Path], root: Path) -> Path:
    """Resolves relative paths to project root, preserving absolute paths."""
    p = Path(path_val)
    if not p.is_absolute():
        return (root / p).resolve()
    return p.resolve()


# Pydantic Configuration Models
class HazardThresholds(BaseModel):
    wastewater_plant_warning_meters: float = 1500.0
    industrial_warning_meters: float = 600.0
    motorway_warning_meters: float = 250.0
    railway_warning_meters: float = 150.0


class AmenityRadius(BaseModel):
    park_search_radius_meters: float = 800.0
    school_search_radius_meters: float = 600.0
    transit_search_radius_meters: float = 1000.0


class CenterCoordinates(BaseModel):
    lat: float
    lon: float


class AltCenterCoordinates(BaseModel):
    name: str
    lat: float
    lon: float


class CountryConfig(BaseModel):
    country_code: str
    city: str
    sheet_tab: str
    currency: str
    center_coordinates: CenterCoordinates
    alt_center_coordinates: Optional[AltCenterCoordinates] = None
    supermarkets: List[str] = Field(default_factory=list)
    hazards: HazardThresholds = Field(default_factory=HazardThresholds)
    amenities: AmenityRadius = Field(default_factory=AmenityRadius)
    outreach_template: Optional[str] = None


class TenantProfileConfig(BaseModel):
    name: str = "Kirill"
    people_count: int = 1
    has_pets: bool = False
    move_in_date: str = "w najbliższym czasie / il prima possibile"


class TelegramConfig(BaseModel):
    bot_token: str = ""
    chat_id: str = ""
    webapp_url: str = ""
    webapp_port: Optional[int] = None
    min_score: int = 60
    auto_send: bool = True

    @property
    def is_configured(self) -> bool:
        """Returns True if valid token and chat_id are present."""
        if not self.bot_token or not self.chat_id:
            return False
        return not any(ph in self.bot_token for ph in PLACEHOLDER_STRINGS if ph)


class GeneralConfig(BaseModel):
    storage_dir: Path = Path("data")
    cache_dir: Path = Path("data/cache")
    logs_dir: Path = Path("logs")
    seen_listings_file: Path = Path("data/seen_listings.json")
    results_csv: Path = Path("data/results.csv")
    results_json: Path = Path("data/results.json")
    spatial_cache_db: Path = Path("data/cache/geospatial_cache.db")
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )


class AIConfig(BaseModel):
    api_key: str = ""
    mock_ai: bool = False
    model_name: str = "gemini-2.5-flash"
    max_images_to_analyze: int = 4
    temperature: float = 0.2
    rate_limit_rpm: int = 14

    @property
    def is_live_available(self) -> bool:
        """Returns True if live AI API key is configured and not in mock mode."""
        if self.mock_ai:
            return False
        k = self.api_key.strip().lower()
        return bool(k and k not in PLACEHOLDER_STRINGS)


class SheetsConfig(BaseModel):
    webhook_url: str = ""
    auto_sync: bool = True
    timeout_sec: float = 15.0
    max_retries: int = 3
    backoff_factor: float = 1.0

    @property
    def is_configured(self) -> bool:
        """Returns True if non-empty, non-placeholder webhook URL is configured."""
        trimmed = self.webhook_url.strip()
        if not trimmed:
            return False
        url_lower = trimmed.lower()
        return not any(ph.lower() in url_lower for ph in PLACEHOLDER_STRINGS if ph)


class Settings(BaseModel):
    project_root: Path
    general: GeneralConfig
    countries: Dict[str, CountryConfig]
    ai: AIConfig
    sheets: SheetsConfig
    tenant_profile: TenantProfileConfig = Field(default_factory=TenantProfileConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)

    def resolve_all_paths(self) -> None:
        """Anchors all file and directory paths in GeneralConfig to project_root."""
        root = self.project_root
        self.general.storage_dir = resolve_to_root(self.general.storage_dir, root)
        self.general.cache_dir = resolve_to_root(self.general.cache_dir, root)
        self.general.logs_dir = resolve_to_root(self.general.logs_dir, root)
        self.general.seen_listings_file = resolve_to_root(self.general.seen_listings_file, root)
        self.general.results_csv = resolve_to_root(self.general.results_csv, root)
        self.general.results_json = resolve_to_root(self.general.results_json, root)
        self.general.spatial_cache_db = resolve_to_root(self.general.spatial_cache_db, root)


def load_raw_yaml(yaml_path: Path) -> Dict[str, Any]:
    """Load settings YAML with graceful fallback if missing or malformed."""
    if not yaml_path.exists():
        logger.info("Configuration file not found at %s. Using default project settings.", yaml_path)
        return {}

    if yaml is None:
        logger.warning("PyYAML not installed. Skipping YAML load and using defaults.")
        return {}

    try:
        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
            if isinstance(data, dict):
                return data
            logger.warning("YAML file %s did not contain a dictionary root. Using defaults.", yaml_path)
            return {}
    except Exception as exc:
        logger.warning("Failed parsing YAML configuration at %s: %s. Using defaults.", yaml_path, exc)
        return {}


def load_settings(
    config_file: Optional[Union[str, Path]] = None,
    project_root: Optional[Union[str, Path]] = None,
) -> Settings:
    """
    Factory function loading settings with complete override hierarchy:
    1. Defaults dictionary
    2. YAML configuration file (`config/settings.yaml`)
    3. `.env` file variables
    4. Process environment variables
    """
    # 1. Determine project root
    root = Path(project_root).resolve() if project_root else find_project_root()

    # 2. Load .env file into os.environ if present
    env_file = root / ".env"
    if env_file.exists():
        dotenv.load_dotenv(dotenv_path=env_file, override=False)
    else:
        dotenv.load_dotenv(override=False)

    # 3. Locate and load YAML
    yaml_target = Path(config_file).resolve() if config_file else (root / "config" / "settings.yaml")
    yaml_data = load_raw_yaml(yaml_target)

    # 4. Deep merge defaults with YAML
    merged: Dict[str, Any] = {
        "general": dict(DEFAULT_SETTINGS_DICT["general"]),
        "countries": dict(DEFAULT_SETTINGS_DICT["countries"]),
        "ai": dict(DEFAULT_SETTINGS_DICT["ai"]),
        "sheets": dict(DEFAULT_SETTINGS_DICT["sheets"]),
        "tenant_profile": dict(DEFAULT_SETTINGS_DICT["tenant_profile"]),
        "telegram": dict(DEFAULT_SETTINGS_DICT["telegram"]),
    }

    if "general" in yaml_data and isinstance(yaml_data["general"], dict):
        merged["general"].update(yaml_data["general"])
    if "countries" in yaml_data and isinstance(yaml_data["countries"], dict):
        for k, v in yaml_data["countries"].items():
            merged["countries"][k] = v
    if "ai" in yaml_data and isinstance(yaml_data["ai"], dict):
        merged["ai"].update(yaml_data["ai"])
    if "sheets" in yaml_data and isinstance(yaml_data["sheets"], dict):
        merged["sheets"].update(yaml_data["sheets"])
    if "tenant_profile" in yaml_data and isinstance(yaml_data["tenant_profile"], dict):
        merged["tenant_profile"].update(yaml_data["tenant_profile"])
    if "telegram" in yaml_data and isinstance(yaml_data["telegram"], dict):
        merged["telegram"].update(yaml_data["telegram"])

    # 5. Apply Environment Variable Overrides
    # Telegram overrides
    env_tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
    if env_tg_token is not None:
        merged["telegram"]["bot_token"] = env_tg_token.strip()

    env_tg_chat = os.getenv("TELEGRAM_CHAT_ID")
    if env_tg_chat is not None:
        merged["telegram"]["chat_id"] = env_tg_chat.strip()

    env_tg_webapp = os.getenv("TELEGRAM_WEBAPP_URL")
    if env_tg_webapp is not None:
        merged["telegram"]["webapp_url"] = env_tg_webapp.strip().rstrip("/")

    env_tg_port = os.getenv("TELEGRAM_WEBAPP_PORT")
    if env_tg_port is not None and env_tg_port.strip():
        try:
            merged["telegram"]["webapp_port"] = int(env_tg_port.strip())
        except ValueError:
            logger.warning("Invalid TELEGRAM_WEBAPP_PORT value: %r", env_tg_port)
    else:
        env_port = os.getenv("PORT")
        if env_port is not None and env_port.strip():
            try:
                merged["telegram"]["webapp_port"] = int(env_port.strip())
            except ValueError:
                logger.warning("Invalid PORT value: %r", env_port)
    # AI overrides
    env_gemini_key = os.getenv("GEMINI_API_KEY")
    if env_gemini_key is not None:
        merged["ai"]["api_key"] = env_gemini_key.strip()

    env_mock_ai = os.getenv("MOCK_AI")
    if env_mock_ai is not None:
        merged["ai"]["mock_ai"] = parse_bool_env(env_mock_ai)

    env_model = os.getenv("GEMINI_MODEL")
    if env_model:
        merged["ai"]["model_name"] = env_model.strip()

    # Sheets overrides
    env_sheets_url = os.getenv("GOOGLE_SHEETS_WEBHOOK_URL")
    if env_sheets_url is not None:
        merged["sheets"]["webhook_url"] = env_sheets_url.strip()

    # General path overrides
    env_seen_path = os.getenv("SEEN_LISTINGS_PATH")
    if env_seen_path:
        merged["general"]["seen_listings_file"] = env_seen_path.strip()

    env_csv_path = os.getenv("RESULTS_CSV_PATH")
    if env_csv_path:
        merged["general"]["results_csv"] = env_csv_path.strip()

    env_json_path = os.getenv("RESULTS_JSON_PATH")
    if env_json_path:
        merged["general"]["results_json"] = env_json_path.strip()

    env_spatial_path = os.getenv("SPATIAL_CACHE_PATH")
    if env_spatial_path:
        merged["general"]["spatial_cache_db"] = env_spatial_path.strip()

    env_storage_dir = (
        os.getenv("RENTSEARCH_DATA_DIR")
        or os.getenv("STORAGE_DIR")
        or os.getenv("DATA_DIR")
    )
    if env_storage_dir:
        merged["general"]["storage_dir"] = env_storage_dir.strip()

    # 6. Instantiate Pydantic model
    settings = Settings(
        project_root=root,
        general=GeneralConfig(**merged["general"]),
        countries={k: CountryConfig(**v) for k, v in merged["countries"].items()},
        ai=AIConfig(**merged["ai"]),
        sheets=SheetsConfig(**merged["sheets"]),
        tenant_profile=TenantProfileConfig(**merged["tenant_profile"]),
        telegram=TelegramConfig(**merged["telegram"]),
    )

    # 7. Normalize all paths relative to root
    settings.resolve_all_paths()

    # 8. Normalize telegram webapp_url
    if settings.telegram.webapp_url:
        settings.telegram.webapp_url = settings.telegram.webapp_url.strip().rstrip("/")

    return settings


# Global cached singleton
_settings_instance: Optional[Settings] = None


def get_settings(
    reload: bool = False,
    config_file: Optional[Union[str, Path]] = None,
    project_root: Optional[Union[str, Path]] = None,
) -> Settings:
    """Retrieve global cached Settings instance with optional reload."""
    global _settings_instance
    if _settings_instance is None or reload:
        _settings_instance = load_settings(config_file=config_file, project_root=project_root)
    return _settings_instance


def ensure_directories(settings: Optional[Settings] = None) -> List[Path]:
    """
    Ensures all required pipeline directories exist and are writable:
    - data/ (storage_dir)
    - logs/ (logs_dir)
    - cache/ (cache_dir)
    - Parent directories for all target files
    Returns list of verified directories.
    """
    s = settings or get_settings()
    required_dirs = {
        s.general.storage_dir,
        s.general.cache_dir,
        s.general.logs_dir,
        s.general.seen_listings_file.parent,
        s.general.results_csv.parent,
        s.general.results_json.parent,
        s.general.spatial_cache_db.parent,
    }

    created_or_verified: List[Path] = []
    for d in sorted(required_dirs):
        try:
            d.mkdir(parents=True, exist_ok=True)
            # Verify writability with safe probe
            probe_file = d / f".write_probe_{os.getpid()}.tmp"
            try:
                probe_file.write_text("ok", encoding="utf-8")
                probe_file.unlink(missing_ok=True)
            except Exception as w_err:
                logger.error("Directory '%s' is not writable: %s", d, w_err)
                raise PermissionError(f"Directory '{d}' is not writable: {w_err}") from w_err
            created_or_verified.append(d)
        except OSError as e:
            logger.error("Failed to create required directory '%s': %s", d, e)
            raise

    logger.debug("Ensured pipeline directories: %s", [str(p) for p in created_or_verified])
    return created_or_verified
