"""Deterministic IDF preparation and explicitly scoped annual thermal metrics."""
import json
from pathlib import Path
import re
import shutil
import subprocess

from thermal_home_modeling.energyplus.result_parser import SQLiteResultParser
from thermal_home_modeling.utilities.files import file_digest, write_json

VARIABLES = {f'{family}_{mode}_j': f'Zone Ideal Loads {label} Total {mode.title()} Energy'
             for family, label in (('supply_air', 'Supply Air'), ('zone', 'Zone')) for mode in ('heating', 'cooling')}


def objects(text):
    stripped = re.sub(r'!.*', '', text)
    return [[v.strip() for v in obj.split(',')] for obj in stripped.split(';') if obj.strip()]


def conditioned_keys(text):
    return [o[1] for o in objects(text) if o[0].lower() == 'zonehvac:idealloadsairsystem']


def add_outputs(text):
    existing = objects(text)
    if not any(o[0].lower() == 'output:sqlite' for o in existing):
        text += '\nOutput:SQLite,SimpleAndTabular;\n'
    for variable in VARIABLES.values():
        if not any(o[0].lower() == 'output:variable' and o[1] == '*' and o[2] == variable and o[3].lower().replace(' ', '') == 'runperiod' for o in existing):
            text += f'Output:Variable,*,{variable},RunPeriod;\n'
    return text


def engine(executable):
    path = Path(shutil.which(str(executable)) or executable).resolve()
    version = subprocess.check_output([str(path), '--version'], text=True).strip()
    if 'Version 26.2.0-' not in version:
        raise ValueError(f'EnergyPlus 26.2.0 required, got {version}')
    transition = path.parent/'PreProcess/IDFVersionUpdater/Transition-V26-1-0-to-V26-2-0'
    if not transition.is_file():
        raise ValueError('Missing official 26.1 to 26.2 transition tool')
    return dict(path=str(path), version=version, sha256=file_digest(path),
                transition=str(transition), transition_sha256=file_digest(transition))


def generate(source, row, directory, engine_info, weather_root=None, foundation_r=None, foundation_edge_ft=None):
    source.validate(row)
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    st = source.state(row)
    if foundation_r is not None:
        st = dict(st, fndR=foundation_r)
    if foundation_edge_ft is not None:
        st = dict(st, edge=foundation_edge_ft)
    text, tag, epw = source.hb.build_state(row['city'], row['house'], str(row['orient']), str(row['wwr']), st)
    (directory/'original.idf').write_text(text)
    working = directory/'transition.idf'
    working.write_text(text)
    for version in ('26-1-0', '26-2-0'):
        name = f'V{version}-Energy+.idd'
        (directory/name).symlink_to(Path(engine_info['transition']).parent/name)
    p = subprocess.run([engine_info['transition'], working.name], cwd=directory, capture_output=True, text=True)
    (directory/'transition.stdout.log').write_text(p.stdout)
    (directory/'transition.stderr.log').write_text(p.stderr)
    candidates = [directory/'transition.idfnew', working]
    transitioned = next((c.read_text() for c in candidates if c.exists() and any(o[0].lower() == 'version' and o[1].startswith('26.2') for o in objects(c.read_text()))), None)
    if p.returncode or transitioned is None:
        raise ValueError('Official IDF transition failed; inspect transition logs')
    final = directory/'final.idf'
    final.write_text(add_outputs(transitioned))
    weather = source.weather(row['city'], weather_root or directory/'weather')
    resolved = dict(row, state=st, city_parameters=source.hb.CITIES[row['city']],
                    house_parameters=source.hb.HOUSES[row['house']], wall_parameters=source.hb.WALLS[row['wall']],
                    window_parameters=source.hb.WINDOWS[row['window']],
                    source=source.provenance(), engine=engine_info, tag=tag, weather_file=str(weather),
                    weather_sha256=file_digest(weather), original_sha256=file_digest(directory/'original.idf'),
                    final_sha256=file_digest(final), conditioned_system_keys=conditioned_keys(transitioned),
                    output_definitions=VARIABLES, validation_foundation_r_override=foundation_r, validation_edge_ft_override=foundation_edge_ft, conversion='official-26.1-to-26.2 plus explicit SQL and annual outputs')
    write_json(directory/'resolved.json', resolved)
    return resolved


def parse(directory, keys):
    if not keys or len(set(k.casefold() for k in keys)) != len(keys):
        raise ValueError('Expected unique conditioned ideal-loads systems')
    totals = {field: 0.0 for field in VARIABLES}
    contributions = {}
    parser = SQLiteResultParser(None)
    for key in keys:
        values = parser.parse_raw_annual_variables(Path(directory), VARIABLES, key=key)
        contributions[key] = values
        for field, value in values.items():
            totals[field] += value['value']
    return dict(totals, **{k.removesuffix('_j')+'_kwh': v/3_600_000 for k, v in totals.items()}, contributions=contributions)
