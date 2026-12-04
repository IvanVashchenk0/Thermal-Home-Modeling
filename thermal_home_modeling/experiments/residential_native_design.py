"""Native research rows and frozen pilot loading for residential-batch."""
import csv
import json
from itertools import product
from pathlib import Path
from thermal_home_modeling.energyplus.residential_native import _CONFIG
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.utilities.files import file_digest,fingerprint

PILOT_SHA256='deb3a594ef8ed3820e4020c5b73771c3a606990f1633e533ce67b7efb9820950'
WALLS=[f'W{i}' for i in (*range(1,10),11,12,13)]


def native_cases(selection,weather_root, *, check=None):
    return list(iter_native_cases(selection, weather_root, check=check))


def iter_native_cases(selection, weather_root, *, check=None):
    selection=Path(selection)
    spec=json.loads((selection.parent/'pilot_spec.json').read_text())
    digest = file_digest(selection)
    if digest!=spec['selected_cases_sha256']:
        raise ValueError('Selection checksum mismatch')
    if spec['count']==4320 and digest!=PILOT_SHA256:
        raise ValueError('Original pilot checksum mismatch')
    seen = set()
    with selection.open(newline='') as f:
        for row in csv.DictReader(f):
            if check:
                check()
            if row['study']!='main':
                raise ValueError('Native residential selection currently requires main-study rows')
            identity_row = {k: int(row[k]) if k in ('wwr','orient','attic','project') else row[k] for k in ('study','city','house','wall','window','wwr','orient','attic','project','state')}
            if fingerprint(identity_row) != row['case_id']:
                raise ValueError('Case identity mismatch')
            case=ResidentialInput(row['city'].lower().replace(' ','_'),Path(weather_root)/_CONFIG['CITIES'][row['city']]['epw'],
                row['house'],row['wall'],float(row['attic']),float(row['orient']),
                model_kind='v37',window_id=row['window'],wwr_percent=float(row['wwr']),case_id=row['case_id'],resolved_parameters=row['parameters'])
            if case.case_id in seen:
                raise ValueError('Selection count or duplicate identity mismatch')
            seen.add(case.case_id)
            yield case
    if len(seen)!=spec['count']:
        raise ValueError('Selection count or duplicate identity mismatch')


def native_count():
    return sum(len(_CONFIG['HOUSES'])*len(WALLS)*len(_CONFIG['STUDY_WINDOWS'])*len(_CONFIG['WWRS'])*len(_CONFIG['ORIENTS'])*len(levels) for levels in _CONFIG['ATTICS'].values())


def enumerate_native_rows():
    """Stable research identities, without generating building models."""
    for city, levels in _CONFIG['ATTICS'].items():
        for house,wall,window,wwr,orient,attic in product(_CONFIG['HOUSES'],WALLS,
                _CONFIG['STUDY_WINDOWS'],_CONFIG['WWRS'],_CONFIG['ORIENTS'],levels):
            row=dict(study='main',city=city,house=house,wall=wall,window=window,
                     wwr=int(wwr),orient=int(orient),attic=int(attic),project=-1,state='')
            yield dict(row,case_id=fingerprint(row))
