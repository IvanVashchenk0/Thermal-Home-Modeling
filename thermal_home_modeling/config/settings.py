"""Environment-backed settings; importing this module has no side effects."""

from dataclasses import dataclass, field, replace
import os
from pathlib import Path

from dotenv import dotenv_values

from thermal_home_modeling.config.output_config import OutputConfig
from thermal_home_modeling.errors import ConfigurationError
from thermal_home_modeling.utilities.paths import ProjectPaths, repository_root, resolve_path
from thermal_home_modeling.utilities.validation import finite_number


@dataclass(frozen=True)
class Settings:
    """Resolved settings for one campaign, injectable in tests."""

    paths: ProjectPaths
    baseline_model: Path
    baseline_parameters: Path
    energyplus_exe: str = "energyplus"
    timeout_seconds: float = 3600
    outputs: OutputConfig = field(default_factory=OutputConfig)
    checkpoint_interval: float = 300.0
    progress_interval: float = 60.0
    cache_validation_workers: int = 4

    def __post_init__(self) -> None:
        if not self.energyplus_exe.strip():
            raise ConfigurationError("ENERGYPLUS_EXE cannot be empty")
        if (isinstance(self.cache_validation_workers, bool) or
                not isinstance(self.cache_validation_workers, int) or self.cache_validation_workers < 1):
            raise ConfigurationError("THM_CACHE_VALIDATION_WORKERS must be a positive integer")
        try:
            for name, value in (
                ("THM_TIMEOUT_SECONDS", self.timeout_seconds),
                ("THM_CHECKPOINT_INTERVAL", self.checkpoint_interval),
                ("THM_PROGRESS_INTERVAL", self.progress_interval),
            ):
                if finite_number(name, value) <= 0:
                    raise ValueError(f"{name} must be positive")
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from exc

    @classmethod
    def from_env(cls, root: Path | None = None, **overrides) -> "Settings":
        """Load root/.env, then environment overrides; never mutate os.environ."""
        root = (root or repository_root()).resolve()
        values = {**dotenv_values(root / ".env"), **os.environ}

        def setting(name: str, default: str) -> str:
            return values.get(name) or default

        paths = ProjectPaths.from_root(root, setting("THM_DATA_DIR", "data"))
        path_overrides = {
            field_name: resolve_path(values[environment], root)
            for field_name, environment in {
                "weather": "THM_WEATHER_DIR", "generated_models": "THM_GENERATED_MODELS_DIR",
                "simulation_outputs": "THM_OUTPUT_DIR", "results": "THM_RESULTS_DIR",
            }.items() if values.get(environment)
        }
        paths = replace(paths, **path_overrides)
        executable = setting("ENERGYPLUS_EXE", "energyplus")
        if "/" in executable or "\\" in executable or executable.startswith("~"):
            executable = str(resolve_path(executable, root))

        def number(field, name, default):
            try:
                value = overrides.get(field)
                return float(values.get(name, default) if value is None else value)
            except (TypeError, ValueError) as exc:
                raise ConfigurationError(f"{name} must be a number") from exc

        cache_workers = overrides.get("cache_validation_workers")
        if cache_workers is None:
            try:
                cache_workers = int(values.get("THM_CACHE_VALIDATION_WORKERS", "4"))
            except (TypeError, ValueError) as exc:
                raise ConfigurationError("THM_CACHE_VALIDATION_WORKERS must be a positive integer") from exc
        try:
            timeout = float(setting("THM_TIMEOUT_SECONDS", "3600"))
        except ValueError as exc:
            raise ConfigurationError("THM_TIMEOUT_SECONDS must be a number") from exc

        return cls(
            paths=paths,
            baseline_model=resolve_path(setting("THM_BASELINE_MODEL", str(paths.baseline_models / "baseline.epJSON")), root),
            baseline_parameters=resolve_path(setting("THM_BASELINE_PARAMETERS", str(paths.baseline_models / "baseline_parameters.json")), root),
            energyplus_exe=executable, timeout_seconds=timeout,
            checkpoint_interval=number("checkpoint_interval", "THM_CHECKPOINT_INTERVAL", 300),
            progress_interval=number("progress_interval", "THM_PROGRESS_INTERVAL", 60),
            cache_validation_workers=cache_workers,
        )

    def weather_path(self, weather_file: str | Path) -> Path:
        """Resolve an experiment's EPW against the configured weather directory."""
        return resolve_path(weather_file, self.paths.weather)
