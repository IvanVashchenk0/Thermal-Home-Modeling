"""Native research rows and frozen pilot loading for residential-batch."""
import csv
import hashlib
import json
from itertools import product
from pathlib import Path
from thermal_home_modeling.energyplus.residential_native import _CONFIG
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.utilities.files import atomic_destination, atomic_directory, file_digest, fingerprint, write_json

PILOT_SHA256='deb3a594ef8ed3820e4020c5b73771c3a606990f1633e533ce67b7efb9820950'
WALLS=[f'W{i}' for i in (*range(1,10),11,12,13)]
ORIGINAL_SELECTION_SHA256 = "29fa4b6a2be210fbec9d078de07d0a426c3e16458d77c291387d1e95d7fb23b8"
MATRIX_COUNT = 414_720
ORIGINAL_COUNT = 41_472
SELECTION_FIELDS = ("case_id", "study", "city", "house", "wall", "window", "wwr", "orient",
                    "attic", "project", "alias_of", "state", "parameters")
FIXED_INPUT_EXPRESSIONS = {
    "ach50": "C['ach50']", "hrv_eff": "C.get('hrv', 0.0)", "ceil_ft": "CEIL_FT",
    **{key: repr(value) for key, value in _CONFIG["operation"].items()},
}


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


def main_research_matrix():
    matrix = {row["case_id"]: row for row in enumerate_native_rows()}
    if len(matrix) != native_count() or len(matrix) != MATRIX_COUNT:
        raise ValueError(f"Expected {MATRIX_COUNT:,} unique native cases, found {len(matrix):,}")
    return matrix


def approved_weather_sha256(city):
    return _CONFIG["weather_sha256"][city]


def resolved_main_parameters(row, spec):
    """Reconstruct the frozen selection metadata using the native research catalog."""
    city = _CONFIG["CITIES"][row["city"]]
    return dict(
        state=dict(ach=city["ach50"], fndR=city["fndR"], edge=city["edgeFt"], hrv=city.get("hrv", 0.0),
                   vent=_CONFIG["operation"]["mech_vent"], wall=row["wall"], window=row["window"], attic=row["attic"]),
        city=city, house=_CONFIG["HOUSES"][row["house"]], wall=_CONFIG["WALLS"][row["wall"]],
        window=_CONFIG["WINDOWS"][row["window"]], win_method="Simple glazing", fnd_method=city["fnd"],
        bsmt_above_ft=1.0, aspect=_CONFIG["ASPECT"], ceiling_ft=_CONFIG["CEIL_FT"],
        fixed_input_defaults=spec.get("fixed_input_default_expressions", FIXED_INPUT_EXPRESSIONS),
    )


def read_original_selection(selection, matrix):
    selection = Path(selection)
    spec = json.loads((selection.parent / "pilot_spec.json").read_text())
    digest = file_digest(selection)
    if digest != ORIGINAL_SELECTION_SHA256 or digest != spec.get("selected_cases_sha256"):
        raise ValueError("Frozen original selection checksum differs")
    original = set()
    with selection.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or ()
        if len(set(fields)) != len(fields) or not set(SELECTION_FIELDS).difference({"alias_of"}).issubset(fields):
            raise ValueError("Original selection columns differ from the native research design")
        for row in reader:
            case_id = row["case_id"]
            expected = matrix.get(case_id)
            if expected is None or case_id in original:
                raise ValueError(f"Unknown or duplicate original case {case_id}")
            parameters = json.loads(row["parameters"]) if row["parameters"] else {}
            if (row.get("alias_of", "") != "" or any(row[key] != str(value) for key, value in expected.items())
                    or parameters not in ({}, resolved_main_parameters(expected, spec))):
                raise ValueError(f"Original case differs from reviewed matrix: {case_id}")
            original.add(case_id)
    if len(original) != ORIGINAL_COUNT or spec.get("count") != ORIGINAL_COUNT:
        raise ValueError(f"Expected {ORIGINAL_COUNT:,} unique original cases, found {len(original):,}")
    return spec, original


def write_native_selection(directory, rows, spec, *, algorithm, **metadata):
    """Write a selection and companion metadata in the format the native CLI reads."""
    directory.mkdir()
    path = directory / "selected_cases.csv"
    count = 0
    with atomic_destination(path) as temporary, temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SELECTION_FIELDS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            parameters = json.dumps(resolved_main_parameters(row, spec), sort_keys=True)
            writer.writerow(dict(row, alias_of="", parameters=parameters))
            count += 1
    digest = file_digest(path)
    write_json(directory / "pilot_spec.json", dict(spec, algorithm=algorithm, count=count,
                                                  selected_cases_sha256=digest, **metadata), durable=True)
    return dict(count=count, selected_cases_sha256=digest)


def write_native_complement(selection, destination, shards=2):
    matrix = main_research_matrix()
    spec, original = read_original_selection(selection, matrix)
    remaining = sorted(matrix.keys() - original)
    if not 2 <= shards <= len(remaining):
        raise ValueError("Choose at least two shards and at most one shard per remaining case")
    matrix_digest = hashlib.sha256()
    for case_id in sorted(matrix):
        matrix_digest.update(case_id.encode("ascii") + b"\n")
    report = dict(matrix_count=len(matrix), original_count=len(original), remaining_count=len(remaining),
                  overlap_count=len(original.intersection(remaining)),
                  complete_coverage=len(original) + len(remaining) == len(matrix),
                  original_selection_sha256=ORIGINAL_SELECTION_SHA256, matrix_case_ids_sha256=matrix_digest.hexdigest(),
                  shards=[])
    quotient, extra = divmod(len(remaining), shards)
    start = 0
    with atomic_directory(Path(destination)) as staging:
        for index in range(shards):
            name = f"shard-{index + 1:03d}"
            end = start + quotient + (index < extra)
            written = write_native_selection(staging / name, (matrix[key] for key in remaining[start:end]), spec,
                                             algorithm="native-main-complement-v1",
                                             original_selection_sha256=ORIGINAL_SELECTION_SHA256,
                                             matrix_case_ids_sha256=report["matrix_case_ids_sha256"],
                                             shard_index=index + 1, shard_count=shards)
            report["shards"].append(dict(directory=name, **written))
            start = end
        write_json(staging / "complement.json", report, durable=True)
    return report
