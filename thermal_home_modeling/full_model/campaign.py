"""Read-only compatibility verification for historical full-model campaigns."""
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import pandas as pd
from thermal_home_modeling.energyplus.runner import EnergyPlusRunner
from thermal_home_modeling.storage.result_store import export_dataframe
from thermal_home_modeling.utilities.files import file_digest, fingerprint, write_json
from thermal_home_modeling.energyplus.residential_native import parse, VARIABLES
from thermal_home_modeling.errors import ThermalModelingError
FIELDS = ('case_id','study','city','house','wall','window','wwr','orient','attic','project','alias_of','state','parameters')
def read(path):
    return json.loads(Path(path).read_text())

@contextmanager
def campaign_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.campaign.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('Campaign already has an active coordinator') from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)

def record_errors(record):
    errors = []
    if not record.get('success'):
        errors.append('unsuccessful result')
    if record.get('output_definitions') != VARIABLES:
        errors.append('output definitions mismatch')
    for path, digest in record.get('artifacts', {}).items():
        if not Path(path).is_file() or file_digest(Path(path)) != digest:
            errors.append(f'missing or changed artifact {path}')
    for required in ('original.idf', 'final.idf', 'resolved.json', 'result.json', 'eplusout.sql', 'eplusout.err', 'eplusout.end'):
        if not any((Path(p).name == required for p in record.get('artifacts', {}))):
            errors.append(f'missing artifact reference {required}')
    raw = Path(record['raw_directory'])
    if record.get('success'):
        kind, message = EnergyPlusRunner._check_completion(raw, 0)
        if kind:
            errors.append(message)
        try:
            resolved = read(Path(record['model_directory']) / 'resolved.json')
            if file_digest(Path(resolved['engine']['path'])) != resolved['engine']['sha256']:
                errors.append('executable hash mismatch')
            if resolved['final_sha256'] != file_digest(Path(record['model_directory']) / 'final.idf'):
                errors.append('resolved model hash mismatch')
            if file_digest(Path(resolved['weather_file'])) != resolved['weather_sha256']:
                errors.append('weather hash mismatch')
            signature = fingerprint(dict(final=resolved['final_sha256'], weather=resolved['weather_sha256'], engine=resolved['engine'], outputs=VARIABLES))
            if signature != record['input_signature'] or resolved['output_definitions'] != VARIABLES:
                errors.append('effective input signature mismatch')
            metrics = parse(raw, resolved['conditioned_system_keys'])
            for key in VARIABLES:
                if metrics[key] != record[key]:
                    errors.append(f'SQL metric mismatch {key}')
        except (OSError, ValueError, KeyError, RuntimeError, ThermalModelingError) as exc:
            errors.append(str(exc))
    return errors

def frame(directory):
    records = [read(p) for p in sorted((Path(directory) / 'records').glob('*.json'))]
    return pd.DataFrame(records)

def exports(directory):
    directory = Path(directory)
    data = frame(directory)
    if not data.empty:
        for col in data:
            if any((isinstance(v, (dict, list)) for v in data[col])):
                data[col] = data[col].map(lambda v: json.dumps(v, sort_keys=True) if isinstance(v, (dict, list)) else v)
        export_dataframe(data, directory, stem='batch_results')
    return data

def verify(directory, *, check_exports=True):
    directory = Path(directory)
    manifest = read(directory / 'campaign.json')
    errors = []
    snapshot = directory / 'catalog_snapshot.json'
    if not snapshot.exists() or file_digest(snapshot) != manifest['source']['catalog_sha256']:
        errors.append('catalog snapshot missing or hash mismatch')
    if file_digest(directory / 'selected_cases.csv') != manifest['selection_sha256']:
        errors.append('selection checksum mismatch')
    with (directory / 'selected_cases.csv').open() as f:
        import csv
        selected = list(csv.DictReader(f))
    expected = {r['case_id']: r for r in selected}
    records = [read(p) for p in sorted((directory / 'records').glob('*.json'))]
    ids = [r['case_id'] for r in records]
    if len(set(ids)) != len(ids):
        errors.append('duplicate case IDs')
    if set(ids) != set(expected):
        errors.append(f'missing/extra indexed records: {len(set(expected) - set(ids))}/{len(set(ids) - set(expected))}')
    for r in records:
        errors.extend((f"{r['case_id']}: {e}" for e in record_errors(r)))
        if r['case_id'] not in expected:
            continue
        if any((str(r.get(key, '')) != str(expected[r['case_id']][key]) for key in FIELDS)):
            errors.append(f"indexed parameters differ from manifest {r['case_id']}")
        if r.get('alias_of', '') != expected[r['case_id']]['alias_of']:
            errors.append('alias relationship changed')
        if r.get('alias_of'):
            base = next((b for b in records if b['case_id'] == r['alias_of']), None)
            if base is None or base.get('input_signature') != r['input_signature']:
                errors.append('broken remodel source reference')
    if check_exports and records:
        expected_frame = frame(directory)
        for col in expected_frame:
            if any((isinstance(v, (dict, list)) for v in expected_frame[col])):
                expected_frame[col] = expected_frame[col].map(lambda v: json.dumps(v, sort_keys=True) if isinstance(v, (dict, list)) else v)
        for suffix in ('csv', 'parquet'):
            try:
                path = directory / f'batch_results.{suffix}'
                actual = pd.read_csv(path, float_precision='round_trip', keep_default_na=False) if suffix == 'csv' else pd.read_parquet(path)
                if set(actual.columns) != set(expected_frame.columns) or len(actual) != len(expected_frame):
                    raise ValueError('export shape mismatch')
                actual = actual.set_index('case_id').sort_index()
                exp = expected_frame.set_index('case_id').sort_index()
                for col in exp:
                    for a, b in zip(actual[col], exp[col]):
                        if pd.isna(b):
                            if not (pd.isna(a) or a == ''):
                                raise ValueError(f'null mismatch {col}')
                        elif isinstance(b, (int, float)) and (not isinstance(b, bool)):
                            if abs(float(a) - float(b)) > max(1e-08, abs(float(b)) * 1e-12):
                                raise ValueError(f'numeric mismatch {col}')
                        elif str(a) != str(b):
                            raise ValueError(f'value mismatch {col}')
            except (OSError, ValueError, KeyError) as exc:
                errors.append(f'{suffix}: {exc}')
    report = dict(complete=not errors, planned=len(expected), indexed=len(records), errors=errors)
    write_json(directory / 'verification.json', report)
    return report
