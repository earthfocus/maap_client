"""Configuration management for MAAP client."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
import logging
import os

from maap_client.constants import (
    DEFAULT_CATALOG_URL,
    DEFAULT_TOKEN_URL,
    DEFAULT_MISSION,
    DEFAULT_MISSION_START,
    DEFAULT_MISSION_END,
    DEFAULT_COLLECTIONS,
    XDG_CONFIG_HOME_DEFAULT,
    XDG_DATA_HOME_DEFAULT,
    XDG_STATE_HOME_DEFAULT,
    LEGACY_DIR,
    APP_DIR_NAME,
    CONFIG_FILENAME,
    CREDENTIALS_FILENAME,
    DATA_DIR_NAME,
    CATALOG_DIR_NAME,
    BUILT_CATALOG_DIR_NAME,
    REGISTRY_DIR_NAME,
    ACTIVE_MISSION_FILENAME,
)
from maap_client.exceptions import InvalidRequestError
from maap_client.missions import MISSIONS, get_mission
from maap_client.utils import normalize_format

logger = logging.getLogger(__name__)


def xdg_base(var: str, default: str) -> Path:
    """An XDG base directory: the variable if set to an absolute path (the spec ignores
    relative ones), else the default."""
    value = os.environ.get(var, "")
    return Path(value) if os.path.isabs(value) else Path(default).expanduser()


@dataclass(frozen=True)
class Locations:
    """Default locations of one layout: the maap config, data and state directories."""

    layout: str  # "xdg" or "legacy"
    config_dir: Path
    data_dir: Path
    state_dir: Path

    @property
    def credentials_file(self) -> Path:
        return self.config_dir / CREDENTIALS_FILENAME

    @property
    def data(self) -> Path:
        return self.data_dir / DATA_DIR_NAME

    @property
    def catalogs(self) -> Path:
        return self.data_dir / CATALOG_DIR_NAME

    @property
    def built_catalogs(self) -> Path:
        return self.data_dir / BUILT_CATALOG_DIR_NAME

    @property
    def registry(self) -> Path:
        return self.state_dir / REGISTRY_DIR_NAME

    @property
    def active_mission_file(self) -> Path:
        return self.state_dir / ACTIVE_MISSION_FILENAME


# (legacy, xdg) directory pairs already warned about in this process
_warned_layouts: set[tuple[Path, Path]] = set()


def default_locations() -> Locations:
    """
    Default locations, resolved now (HOME and XDG_* may change between calls).

    XDG when its maap data or state directory exists; else legacy when ~/.maap
    exists (installs from before 0.3.1); else XDG. The config directory does not
    decide: a legacy user who moves only config.toml keeps data and registry together.
    """
    xdg = Locations(
        "xdg",
        xdg_base("XDG_CONFIG_HOME", XDG_CONFIG_HOME_DEFAULT) / APP_DIR_NAME,
        xdg_base("XDG_DATA_HOME", XDG_DATA_HOME_DEFAULT) / APP_DIR_NAME,
        xdg_base("XDG_STATE_HOME", XDG_STATE_HOME_DEFAULT) / APP_DIR_NAME,
    )
    legacy_dir = Path(LEGACY_DIR).expanduser()
    xdg_in_use = [d for d in (xdg.data_dir, xdg.state_dir) if d.exists()]
    if xdg_in_use:
        if legacy_dir.exists() and (legacy_dir, xdg_in_use[0]) not in _warned_layouts:
            _warned_layouts.add((legacy_dir, xdg_in_use[0]))
            logger.warning(
                f"Both {legacy_dir} and {xdg_in_use[0]} exist; using the XDG locations. "
                f"Move or remove {legacy_dir} (see docs/CONFIG.md, Migration)."
            )
        return xdg
    if legacy_dir.exists():
        return Locations("legacy", legacy_dir, legacy_dir, legacy_dir)
    return xdg


def find_config_file(explicit: Optional[Path] = None) -> Optional[Path]:
    """
    The config file to read: ``explicit`` (-c), else MAAP_CONFIG, else the XDG one,
    else the legacy ~/.maap one, else None. An explicit or MAAP_CONFIG path that does
    not exist is an error rather than a silent fallback to defaults.
    """
    for path, origin in ((explicit, "-c"), (os.environ.get("MAAP_CONFIG"), "MAAP_CONFIG")):
        if path:
            path = Path(path).expanduser()
            if not path.is_file():
                raise InvalidRequestError(f"Config file not found: {path} (from {origin})")
            return path
    for base in (
        xdg_base("XDG_CONFIG_HOME", XDG_CONFIG_HOME_DEFAULT) / APP_DIR_NAME,
        Path(LEGACY_DIR).expanduser(),
    ):
        if (base / CONFIG_FILENAME).is_file():
            return base / CONFIG_FILENAME
    return None


def ensure_app_dir(path: Path) -> None:
    """Create the maap directory holding ``path`` with mode 0700 (XDG spec) if missing.

    Only the current layout's maap config/data/state directories are created here;
    a path outside them is left to the caller's own mkdir.
    """
    loc = default_locations()
    for base in (loc.config_dir, loc.data_dir, loc.state_dir):
        if path.is_relative_to(base) and not base.exists():
            base.parent.mkdir(parents=True, exist_ok=True)
            base.mkdir(mode=0o700, exist_ok=True)
            return

# Keys of a legacy [mission] section read as overrides of the named mission.
LEGACY_MISSION_KEYS = ("start", "end", "collections", "collections_extend")
# Keys of a [missions.X] table.
MISSION_KEYS = (*LEGACY_MISSION_KEYS, "default_format")


def _config_mission(name: str, where: str) -> str:
    """Canonical name of a mission named in config.toml; an unknown name is an invalid request."""
    try:
        return get_mission(name).name
    except ValueError as e:
        raise InvalidRequestError(f"{e} (config.toml {where})") from e


def _config_formats(value: Any, where: str) -> tuple[str, ...]:
    """
    Format tokens of a ``default_format`` (a string or a list of strings),
    normalised like ``--format`` (``" .H5 "`` -> ``"h5"``); anything else, or
    an empty token, is an invalid request.
    """
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise InvalidRequestError(
            f"default_format must be a string or a list of strings (config.toml {where})"
        )
    formats = tuple(map(normalize_format, values))
    if not all(formats):
        raise InvalidRequestError(f"default_format has an empty format (config.toml {where})")
    return formats


@dataclass
class MaapConfig:
    """Central configuration for MAAP client."""

    # Directories
    data_dir: Path = field(default_factory=lambda: default_locations().data)
    catalog_dir: Path = field(default_factory=lambda: default_locations().catalogs)
    built_catalog_dir: Path = field(default_factory=lambda: default_locations().built_catalogs)
    registry_dir: Path = field(default_factory=lambda: default_locations().registry)

    # Credentials
    credentials_file: Path = field(default_factory=lambda: default_locations().credentials_file)

    # API endpoints
    catalog_url: str = DEFAULT_CATALOG_URL
    token_url: str = DEFAULT_TOKEN_URL

    # Mission settings
    mission: str = DEFAULT_MISSION
    mission_start: str = DEFAULT_MISSION_START
    mission_end: str = DEFAULT_MISSION_END

    # Known collections
    collections: list[str] = field(default_factory=lambda: DEFAULT_COLLECTIONS.copy())

    # Formats tried in order when no --format is given
    default_formats: tuple[str, ...] = get_mission(DEFAULT_MISSION).default_formats

    # Mission chosen in config.toml (default_mission or legacy [mission].name)
    default_mission: Optional[str] = None

    # Parsed [missions.X] tables (and a legacy [mission] section), by canonical mission name
    mission_overrides: dict[str, dict] = field(default_factory=dict)

    def effective_collections(self, mission: str) -> list[str]:
        """Collections of a mission: its profile, replaced or extended by the config."""
        profile = get_mission(mission)
        overrides = self.mission_overrides.get(profile.name, {})
        collections = list(overrides.get("collections") or profile.collections)
        for collection in overrides.get("collections_extend") or ():
            if collection not in collections:
                collections.append(collection)
        return collections

    def extra_collections(self) -> dict[str, list[str]]:
        """
        Collections the config names for each mission (``collections`` and
        ``collections_extend``), the ``extra`` of ``missions.mission_for_collection``.
        """
        return {
            name: [
                *(overrides.get("collections") or ()),
                *(overrides.get("collections_extend") or ()),
            ]
            for name, overrides in self.mission_overrides.items()
        }

    def apply_mission(self, mission: str) -> None:
        """Set the mission settings from its profile and the config overrides."""
        profile = get_mission(mission)
        overrides = self.mission_overrides.get(profile.name, {})
        self.mission = profile.name
        self.mission_start = overrides.get("start") or profile.start
        self.mission_end = overrides.get("end") or profile.end
        self.collections = self.effective_collections(profile.name)
        self.default_formats = overrides.get("default_format") or profile.default_formats

    def _check_collections_unique(self) -> None:
        """
        A collection belongs to exactly one mission (its profile or the config
        naming it); raise InvalidRequestError otherwise, so that
        ``mission_for_collection`` is unambiguous.
        """
        extra = self.extra_collections()
        owners: dict[str, str] = {}
        for name, profile in MISSIONS.items():
            for collection in dict.fromkeys([*profile.collections, *extra.get(name, ())]):
                if collection in owners:
                    raise InvalidRequestError(
                        f"Collection '{collection}' is listed in missions {owners[collection]} "
                        f"and {name}; a collection belongs to one mission"
                    )
                owners[collection] = name

    @classmethod
    def from_env(cls) -> "MaapConfig":
        """Load configuration from environment variables."""
        config = cls()

        if env_data := os.environ.get("MAAP_DATA_DIR"):
            config.data_dir = Path(env_data).expanduser()
        if env_catalog := os.environ.get("MAAP_CATALOG_DIR"):
            config.catalog_dir = Path(env_catalog).expanduser()
        if env_built_catalog := os.environ.get("MAAP_BUILT_CATALOG_DIR"):
            config.built_catalog_dir = Path(env_built_catalog).expanduser()
        if env_registry := os.environ.get("MAAP_REGISTRY_DIR"):
            config.registry_dir = Path(env_registry).expanduser()
        if env_creds := os.environ.get("MAAP_CREDENTIALS_FILE"):
            config.credentials_file = Path(env_creds).expanduser()
        if env_catalog_url := os.environ.get("MAAP_CATALOG_URL"):
            config.catalog_url = env_catalog_url
        if env_mission_start := os.environ.get("MAAP_MISSION_START"):
            config.mission_start = env_mission_start
        if env_mission_end := os.environ.get("MAAP_MISSION_END"):
            config.mission_end = env_mission_end

        return config

    @classmethod
    def from_file(cls, config_path: Optional[Path], mission: Optional[str] = None) -> "MaapConfig":
        """
        Load configuration from TOML file (None or a missing file: defaults only).

        The mission settings come from the profile of ``mission`` (or the
        configured default mission, else EarthCARE) with its overrides applied.
        """
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib

        config = cls()

        data = {}
        if config_path is not None and config_path.exists():
            with open(config_path, "rb") as f:
                data = tomllib.load(f)

        # Parse paths section
        if paths := data.get("paths"):
            if data_dir := paths.get("data_dir"):
                config.data_dir = Path(data_dir).expanduser()
            if catalog_dir := paths.get("catalog_dir"):
                config.catalog_dir = Path(catalog_dir).expanduser()
            if built_catalog_dir := paths.get("built_catalog_dir"):
                config.built_catalog_dir = Path(built_catalog_dir).expanduser()
            if registry_dir := paths.get("registry_dir"):
                config.registry_dir = Path(registry_dir).expanduser()
            if creds := paths.get("credentials_file"):
                config.credentials_file = Path(creds).expanduser()

        # Parse api section
        if api := data.get("api"):
            if catalog_url := api.get("catalog_url"):
                config.catalog_url = catalog_url
            if token_url := api.get("token_url"):
                config.token_url = token_url

        # Legacy [mission] section: overrides of the named mission, which is also the default
        if legacy := data.get("mission"):
            name = _config_mission(legacy.get("name") or DEFAULT_MISSION, "[mission] name")
            config.mission_overrides[name] = {
                key: legacy[key] for key in LEGACY_MISSION_KEYS if key in legacy
            }
            if legacy.get("name"):
                config.default_mission = name

        # [missions.X] tables
        for key, table in (data.get("missions") or {}).items():
            where = f"[missions.{key}]"
            overrides = dict(table)
            for unknown in sorted(set(overrides) - set(MISSION_KEYS)):
                logger.warning(
                    f"Ignoring unknown key '{unknown}' in config.toml {where} "
                    f"(allowed: {', '.join(MISSION_KEYS)})"
                )
            if "default_format" in overrides:
                overrides["default_format"] = _config_formats(overrides["default_format"], where)
            config.mission_overrides.setdefault(_config_mission(key, where), {}).update(overrides)

        if default_mission := data.get("default_mission"):
            config.default_mission = _config_mission(default_mission, "default_mission")

        config._check_collections_unique()
        config.apply_mission(mission or config.default_mission or DEFAULT_MISSION)

        return config

    @classmethod
    def load(
        cls, config_path: Optional[Path] = None, mission: Optional[str] = None
    ) -> "MaapConfig":
        """
        Load configuration with priority:
        1. Environment variables
        2. Config file (``config_path``, MAAP_CONFIG, XDG or legacy; see find_config_file)
        3. Defaults

        Mission settings come from the profile of ``mission`` (or the
        configured default mission, else EarthCARE) and its config overrides;
        MAAP_MISSION_START/END apply on top.
        """
        config = cls.from_file(find_config_file(config_path), mission)

        # Override with environment variables
        env_config = cls.from_env()
        if os.environ.get("MAAP_DATA_DIR"):
            config.data_dir = env_config.data_dir
        if os.environ.get("MAAP_CATALOG_DIR"):
            config.catalog_dir = env_config.catalog_dir
        if os.environ.get("MAAP_BUILT_CATALOG_DIR"):
            config.built_catalog_dir = env_config.built_catalog_dir
        if os.environ.get("MAAP_REGISTRY_DIR"):
            config.registry_dir = env_config.registry_dir
        if os.environ.get("MAAP_CREDENTIALS_FILE"):
            config.credentials_file = env_config.credentials_file
        if os.environ.get("MAAP_CATALOG_URL"):
            config.catalog_url = env_config.catalog_url
        if os.environ.get("MAAP_MISSION_START"):
            config.mission_start = env_config.mission_start
        if os.environ.get("MAAP_MISSION_END"):
            config.mission_end = env_config.mission_end

        return config

    def ensure_directories(self) -> None:
        """Create required directories if they don't exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.catalog_dir.mkdir(parents=True, exist_ok=True)
        self.built_catalog_dir.mkdir(parents=True, exist_ok=True)
        self.registry_dir.mkdir(parents=True, exist_ok=True)

        # Ensure credentials directory exists
        self.credentials_file.parent.mkdir(parents=True, exist_ok=True)
