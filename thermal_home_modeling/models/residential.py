"""Implemented residential dimensions only; unsupported fields are errors."""
from dataclasses import asdict, dataclass
from pathlib import Path

@dataclass(frozen=True)
class ResidentialInput:
    city_id: str
    weather_file: Path
    house_id: str = "1S"
    wall_id: str = "W3"
    attic_r_ip: float = 49
    orientation_deg: float = 0

    model_kind: str = 'v0'
    window_id: str = 'Dual 366'
    wwr_percent: float = 19
    case_id: str = ''
    resolved_parameters: str = ''

    def __post_init__(self):
        object.__setattr__(self, 'weather_file', Path(self.weather_file).resolve())
        object.__setattr__(self, 'attic_r_ip', float(self.attic_r_ip))
        object.__setattr__(self, 'orientation_deg', float(self.orientation_deg))

    def to_dict(self):
        row = {**asdict(self), "weather_file": str(self.weather_file.resolve())}
        if self.model_kind == 'v0':
            for key in ('model_kind','window_id','wwr_percent','case_id','resolved_parameters'):
                row.pop(key)
        return row
