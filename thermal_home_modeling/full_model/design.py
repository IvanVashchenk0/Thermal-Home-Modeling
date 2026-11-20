"""Pinned private source, research crosswalk, and deterministic experiment designs."""
import csv
import io
import itertools
import json
from pathlib import Path
import random
import types
import zipfile

from thermal_home_modeling.utilities.files import atomic_destination, file_digest, fingerprint, write_json

ARCHIVE_SHA = '33767db6999d5cc429ad90c56b1a30e027407521e548d895618b8d23009797b5'
CATALOG_REVISION = '2b5c855486f4ff29307203d7fcb5205a391b070f5d85d135e60f45c152f3f3c6'
WALLS = tuple(f'W{i}' for i in (*range(1, 10), 11, 12, 13))
FIELDS = ('case_id', 'study', 'city', 'house', 'wall', 'window', 'wwr', 'orient', 'attic', 'project', 'alias_of', 'state', 'parameters')


class Source:
    def __init__(self, archive, catalog):
        self.archive = Path(archive).resolve()
        self.catalog = Path(catalog).resolve()
        if file_digest(self.archive) != ARCHIVE_SHA:
            raise ValueError('Expected the audited House IDF Builder v3.7 archive SHA-256')
        self.catalog_data = json.loads(self.catalog.read_text())
        if self.catalog_data['workbook_sha256'] != CATALOG_REVISION:
            raise ValueError('Unexpected research catalog revision')
        self.members = {}
        with zipfile.ZipFile(self.archive) as z:
            for name in z.namelist():
                if not name.endswith('/'):
                    self.members[name] = z.read(name)
        self.hb = types.ModuleType('private_house_idf_builder_v37')
        name = 'house_idf_builder/house_idf_builder.py'
        self.hb.__file__ = str(self.archive) + '/' + name
        exec(compile(self.members[name], self.hb.__file__, 'exec'), self.hb.__dict__)
        cells = self.catalog_data['sheets']['Cities']['cells']
        import ast
        tree = ast.parse(self.members[name])
        self.defaults = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'SV' and len(node.args) == 2:
                value = node.args[1]
                self.defaults[ast.literal_eval(node.args[0])] = ast.unparse(value)
        self.attics = {}
        for row in range(6, 12):
            city = cells[f'B{row}']['value']
            levels = tuple(cells[f'{col}{row}']['value'] for col in 'KLMN')
            if len(set(levels)) != 4 or any(not isinstance(x, (int, float)) for x in levels):
                raise ValueError(f'Missing four eligible attic levels for {city}')
            if min(levels) < self.hb.CITIES[city]['attic']:
                raise ValueError('Attic below city minimum')
            self.attics[city] = levels
        if set(self.attics) != set(self.hb.CITIES):
            raise ValueError('Attic city mapping mismatch')

    def provenance(self):
        import hashlib
        return {'builder_version': '3.7', 'archive_sha256': ARCHIVE_SHA,
                'catalog_revision': CATALOG_REVISION, 'catalog_sha256': file_digest(self.catalog),
                'members': {k: hashlib.sha256(v).hexdigest() for k, v in self.members.items()},
                'attic_source': 'Cities!K6:N11; Sources #34, team decision 2026-10-14',
                'attics': self.attics,
                'factors': dict(cities=list(self.hb.CITIES), houses=list(self.hb.HOUSES), walls=WALLS,
                                windows=self.hb.STUDY_WINDOWS, wwr_percent=(5,19,32,46,60), orientation_degrees=(0,45,90,135)),
                'city_baseline_states': {city:self.hb.code_state(city) for city in self.hb.CITIES},
                'fixed_input_default_expressions': self.defaults,
                'design_policy': 'All twelve study walls and twelve simple-glazing windows in every city; code status is descriptive',
                'primary_metric': 'Zone Ideal Loads Supply Air Total Heating/Cooling Energy',
                'secondary_metric': 'Zone Ideal Loads Zone Total Heating/Cooling Energy'}

    def weather(self, city, directory):
        path = Path(directory) / self.hb.CITIES[city]['epw']
        data = self.members['house_idf_builder/weather/' + path.name]
        import hashlib
        if path.exists():
            if file_digest(path) != hashlib.sha256(data).hexdigest():
                raise ValueError(f'Weather changed: {path}')
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with atomic_destination(path) as temporary:
                temporary.write_bytes(data)
        return path.resolve()

    def state(self, row):
        if row['study'] == 'main':
            return dict(self.hb.code_state(row['city']), wall=row['wall'], window=row['window'], attic=row['attic'])
        return json.loads(row['state'])

    def validate(self, row):
        if row['city'] not in self.hb.CITIES or row['house'] not in self.hb.HOUSES:
            raise ValueError('Unknown city or house')
        if row['wwr'] not in (5, 19, 32, 46, 60) or row['orient'] not in (0, 45, 90, 135):
            raise ValueError('Invalid WWR or orientation')
        if row['study'] == 'main':
            if row['wall'] not in WALLS or row['window'] not in self.hb.STUDY_WINDOWS or row['attic'] not in self.attics[row['city']]:
                raise ValueError('Ineligible main-study combination')
        elif row['study'] == 'remodel':
            st = self.hb.remodel_projects(row['city'], row['house'])[row['project']][2]
            if self.state(row) != st or row['wwr'] not in (5, 19, 32):
                raise ValueError('Remodel state differs from source planner')
        else:
            raise ValueError('Unknown study')
        expected = case(self, row['city'], row['house'], row['wall'], row['window'], row['wwr'], row['orient'], row['attic'],
                        study=row['study'], project=row['project'], state=self.state(row) if row['study']=='remodel' else None)
        if row['parameters'] != expected['parameters']:
            raise ValueError('Resolved parameters changed')
        if row['case_id'] != identity(row):
            raise ValueError('Case identity mismatch')


def identity(row):
    return fingerprint({k: row[k] for k in FIELDS if k not in ('case_id', 'alias_of', 'parameters')})


def case(source, city, house, wall, window, wwr, orient, attic, *, study='main', project=-1, state=None):
    row = dict(study=study, city=city, house=house, wall=wall, window=window,
               wwr=int(wwr), orient=int(orient), attic=int(attic), project=project,
               alias_of='', state=json.dumps(state, sort_keys=True) if state else '')
    row['case_id'] = identity(row)
    st = source.state(row)
    row['parameters'] = json.dumps(dict(state=st, city=source.hb.CITIES[city], house=source.hb.HOUSES[house],
        wall=source.hb.WALLS[wall], window=source.hb.WINDOWS[window],
        win_method='Simple glazing', fnd_method=source.hb.CITIES[city]['fnd'], bsmt_above_ft=1.0,
        aspect=source.hb.ASPECT, ceiling_ft=source.hb.CEIL_FT,
        fixed_input_defaults=source.defaults), sort_keys=True)
    return row


def enumerate_cases(source, study='main'):
    hb = source.hb
    for city in hb.CITIES:
        if study == 'main':
            for h, wall, win, wwr, orient, attic in itertools.product(hb.HOUSES, WALLS, hb.STUDY_WINDOWS, hb.WWRS, hb.ORIENTS, source.attics[city]):
                yield case(source, city, h, wall, win, wwr, orient, attic)
        elif study == 'remodel':
            for h, wwr, orient in itertools.product(hb.HOUSES, hb.REMODEL_WWRS, hb.ORIENTS):
                projects = hb.remodel_projects(city, h)
                base_id = None
                for i, (_, _, st) in enumerate(projects):
                    row = case(source, city, h, st['wall'], st['window'], wwr, orient, st['attic'], study=study, project=i, state=st)
                    if i == 0:
                        base_id = row['case_id']
                    elif hb._same(st, projects[0][2]):
                        row['alias_of'] = base_id
                    yield row
        else:
            raise ValueError('Study must be main or remodel')


def pilot(source, seed=42):
    rng = random.Random(seed)
    rows = []
    # A shared set of pair blocks gives identical envelope comparisons across climates.
    for house, wwr in itertools.product(source.hb.HOUSES, (5, 19, 32, 46, 60)):
        walls, wins = list(WALLS), list(source.hb.STUDY_WINDOWS)
        rng.shuffle(walls)
        rng.shuffle(wins)
        for block in range(6):
            for city in source.hb.CITIES:
                for wall, win in itertools.product(walls[2*block:2*block+2], wins[2*block:2*block+2]):
                    n = (list(source.hb.HOUSES).index(house)*5 + (5,19,32,46,60).index(wwr))*6 + block
                    rows.append(case(source, city, house, wall, win, wwr, (n % 4)*45, source.attics[city][(n//4+n%4)%4]))
    return sorted(rows, key=lambda r: r['case_id'])


def save_selection(source, directory, rows, *, seed=None, algorithm='full-factorial-v1'):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    with (directory/'selected_cases.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)
    spec = dict(source.provenance(), count=len(rows), seed=seed, algorithm=algorithm,
                selected_cases_sha256=file_digest(directory/'selected_cases.csv'))
    write_json(directory/'pilot_spec.json', spec)
    return spec


def load_selection(source, directory):
    directory = Path(directory)
    spec = json.loads((directory/'pilot_spec.json').read_text())
    for key in ('archive_sha256', 'catalog_revision', 'catalog_sha256'):
        if spec[key] != source.provenance()[key]:
            raise ValueError('Saved source/catalog mismatch')
    if file_digest(directory/'selected_cases.csv') != spec['selected_cases_sha256']:
        raise ValueError('Selected-case manifest checksum changed')
    with (directory/'selected_cases.csv').open(newline='') as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        for key in ('wwr', 'orient', 'attic', 'project'):
            row[key] = int(row[key])
        source.validate(row)
    if len(rows) != spec['count'] or len({r['case_id'] for r in rows}) != len(rows):
        raise ValueError('Manifest count or uniqueness mismatch')
    return spec, rows
