"""Resumable full-model campaigns with shared coordination and atomic exports."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import statistics
import time
from uuid import uuid4

import pandas as pd

from thermal_home_modeling.energyplus.runner import EnergyPlusRunner
from thermal_home_modeling.experiments.coordinator import coordinate_cases
from thermal_home_modeling.experiments.cpu_resources import cpu_limits
from thermal_home_modeling.storage.result_store import export_dataframe
from thermal_home_modeling.utilities.files import file_digest, fingerprint, write_json
from .design import load_selection, FIELDS
from .model import engine, generate, parse, VARIABLES, objects
from thermal_home_modeling.errors import ThermalModelingError


def read(path):
    return json.loads(Path(path).read_text())


@contextmanager
def campaign_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory/'.campaign.lock').open('a') as lock:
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
        if not any(Path(p).name == required for p in record.get('artifacts', {})):
            errors.append(f'missing artifact reference {required}')
    raw = Path(record['raw_directory'])
    if record.get('success'):
        kind, message = EnergyPlusRunner._check_completion(raw, 0)
        if kind:
            errors.append(message)
        try:
            resolved = read(Path(record['model_directory'])/'resolved.json')
            if file_digest(Path(resolved['engine']['path'])) != resolved['engine']['sha256']:
                errors.append('executable hash mismatch')
            if resolved['final_sha256'] != file_digest(Path(record['model_directory'])/'final.idf'):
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
    records = [read(p) for p in sorted((Path(directory)/'records').glob('*.json'))]
    return pd.DataFrame(records)


def exports(directory):
    directory = Path(directory)
    data = frame(directory)
    if not data.empty:
        # Nested provenance is canonical JSON in both portable export formats.
        for col in data:
            if any(isinstance(v, (dict, list)) for v in data[col]):
                data[col] = data[col].map(lambda v: json.dumps(v, sort_keys=True) if isinstance(v, (dict, list)) else v)
        export_dataframe(data, directory, stem='batch_results')
    return data


def verify(directory, *, check_exports=True):
    directory = Path(directory)
    manifest = read(directory/'campaign.json')
    errors = []
    snapshot = directory/'catalog_snapshot.json'
    if not snapshot.exists() or file_digest(snapshot) != manifest['source']['catalog_sha256']:
        errors.append('catalog snapshot missing or hash mismatch')
    if file_digest(directory/'selected_cases.csv') != manifest['selection_sha256']:
        errors.append('selection checksum mismatch')
    with (directory/'selected_cases.csv').open() as f:
        import csv
        selected = list(csv.DictReader(f))
    expected = {r['case_id']: r for r in selected}
    records = [read(p) for p in sorted((directory/'records').glob('*.json'))]
    ids = [r['case_id'] for r in records]
    if len(set(ids)) != len(ids):
        errors.append('duplicate case IDs')
    if set(ids) != set(expected):
        errors.append(f'missing/extra indexed records: {len(set(expected)-set(ids))}/{len(set(ids)-set(expected))}')
    for r in records:
        errors.extend(f"{r['case_id']}: {e}" for e in record_errors(r))
        if r['case_id'] not in expected:
            continue
        if any(str(r.get(key, '')) != str(expected[r['case_id']][key]) for key in FIELDS):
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
            if any(isinstance(v, (dict, list)) for v in expected_frame[col]):
                expected_frame[col] = expected_frame[col].map(lambda v: json.dumps(v, sort_keys=True) if isinstance(v, (dict,list)) else v)
        for suffix in ('csv', 'parquet'):
            try:
                path = directory/f'batch_results.{suffix}'
                actual = pd.read_csv(path, float_precision='round_trip', keep_default_na=False) if suffix == 'csv' else pd.read_parquet(path)
                # CSV has no typed nulls. Compare canonical string values with numeric tolerance.
                if set(actual.columns) != set(expected_frame.columns) or len(actual) != len(expected_frame):
                    raise ValueError('export shape mismatch')
                actual = actual.set_index('case_id').sort_index()
                exp = expected_frame.set_index('case_id').sort_index()
                for col in exp:
                    for a, b in zip(actual[col], exp[col]):
                        if pd.isna(b):
                            if not (pd.isna(a) or a == ''):
                                raise ValueError(f'null mismatch {col}')
                        elif isinstance(b, (int, float)) and not isinstance(b, bool):
                            if abs(float(a)-float(b)) > max(1e-8, abs(float(b))*1e-12):
                                raise ValueError(f'numeric mismatch {col}')
                        elif str(a) != str(b):
                            raise ValueError(f'value mismatch {col}')
            except (OSError, ValueError, KeyError) as exc:
                errors.append(f'{suffix}: {exc}')
    report = dict(complete=not errors, planned=len(expected), indexed=len(records), errors=errors)
    write_json(directory/'verification.json', report)
    return report


def run(source, selection, directory, executable, workers='auto', fresh=False):
    directory = Path(directory).resolve()
    spec, rows = load_selection(source, selection)
    info = engine(executable)
    limits = cpu_limits()
    requested = 36 if workers == 'auto' else int(workers)
    if requested < 1:
        raise ValueError('workers must be positive')
    effective = min(36, requested, limits['available_cpus'], len(rows))
    if not effective:
        raise ValueError('Empty campaign')
    with campaign_lock(directory):
        manifest_path = directory/'campaign.json'
        if manifest_path.exists():
            manifest = read(manifest_path)
            if manifest['selection_sha256'] != spec['selected_cases_sha256'] or manifest['engine'] != info:
                raise ValueError('Resume selection or engine changed')
        else:
            import shutil
            shutil.copy2(Path(selection)/'selected_cases.csv', directory/'selected_cases.csv')
            shutil.copy2(Path(selection)/'pilot_spec.json', directory/'pilot_spec.json')
            manifest = dict(workflow='full_model_v37', selection_sha256=spec['selected_cases_sha256'], engine=info,
                            source=source.provenance(), planned=len(rows), attempts=[])
        import shutil
        snapshot = directory/'catalog_snapshot.json'
        if not snapshot.exists():
            shutil.copy2(source.catalog, snapshot)
        if file_digest(snapshot) != spec['catalog_sha256']:
            raise ValueError('Campaign catalog snapshot changed')
        attempt = dict(id=uuid4().hex, started_at=datetime.now(timezone.utc).isoformat(),
                       slurm_job_id=os.environ.get('SLURM_JOB_ID'), cpu_limits=limits, effective_workers=effective,
                       allocated_cpus=limits['slurm_cpus_per_task'], status='running')
        manifest['attempts'].append(attempt)
        write_json(manifest_path, manifest)
        (directory/'records').mkdir(exist_ok=True)
        cache_root = directory.parent/'full_model_cache'
        cache_root.mkdir(exist_ok=True)
        start = time.perf_counter()
        print(json.dumps(dict(effective_workers=effective, cpu_limits=limits)), flush=True)
        def execute(index):
            row = rows[index]
            previous = directory/'records'/f"{row['case_id']}.json"
            if not fresh and not previous.exists():
                for durable in sorted((directory/'cases'/row['case_id']).glob('*/result.json'), reverse=True):
                    recovered = read(durable)
                    recovered['artifacts'] = {str(p): file_digest(p) for p in durable.parent.rglob('*') if p.is_file() and not p.is_symlink()}
                    if not record_errors(recovered):
                        return dict(recovered, cached=True, runtime_seconds=None, attempt_id=attempt['id'])
            if not fresh and previous.exists():
                saved = read(previous)
                if not record_errors(saved):
                    return dict(saved, cached=True, runtime_seconds=None, attempt_id=attempt['id'])
            case_root = directory/'cases'/row['case_id']/uuid4().hex
            model_dir = case_root/'model'
            raw = case_root/'raw'
            result = dict(row, success=False, cached=False, attempt_id=attempt['id'],
                          slurm_job_id=attempt['slurm_job_id'], model_directory=str(model_dir), raw_directory=str(raw),
                          output_definitions=VARIABLES, runtime_seconds=None, error=None,
                          archive_sha256=spec['archive_sha256'], catalog_revision=spec['catalog_revision'])
            try:
                resolved = generate(source, row, model_dir, info, directory/'weather')
                result['input_signature'] = fingerprint(dict(final=resolved['final_sha256'], weather=resolved['weather_sha256'], engine=info, outputs=VARIABLES))
                result['physical_signature'] = fingerprint(dict(objects=objects((model_dir/'final.idf').read_text()), weather=resolved['weather_sha256']))
                cache_path = cache_root/(result['input_signature']+'.json')
                if not fresh and cache_path.exists():
                    cached = read(cache_path)
                    if not record_errors(cached):
                        return dict(cached, **row, cached=True, runtime_seconds=None, attempt_id=attempt['id'],
                                    slurm_job_id=attempt['slurm_job_id'], reused_simulation_id=cached['case_id'])
                result.update(model_sha256=resolved['final_sha256'], weather_sha256=resolved['weather_sha256'], executable_sha256=info['sha256'])
                execution = EnergyPlusRunner((info['path'],)).run(model_dir/'final.idf', Path(resolved['weather_file']), raw, simulation_id=row['case_id'])
                result.update(runtime_seconds=execution.runtime_seconds, original_runtime_seconds=execution.runtime_seconds,
                              started_at=execution.started_at, finished_at=execution.finished_at)
                result['execution'] = asdict(execution)
                if not execution.success:
                    raise ValueError(execution.error_message)
                result.update(parse(raw, resolved['conditioned_system_keys']))
                result['warning_count'] = (raw/'eplusout.err').read_text(errors='replace').count('** Warning **')
                result['success'] = True
            except Exception as exc:
                result['error'] = f'{type(exc).__name__}: {exc}'
            case_root.mkdir(parents=True, exist_ok=True)
            write_json(case_root/'result.json', result)
            result['artifacts'] = {str(p): file_digest(p) for p in case_root.rglob('*') if p.is_file() and not p.is_symlink()}
            return result
        # Aliases are committed only after their source records exist.
        jobs = [r for r in rows if not r['alias_of']]
        indices = {r['case_id']: i for i, r in enumerate(rows)}
        finished = 0
        def event(kind, index, result):
            nonlocal finished
            if kind == 'finished':
                write_json(directory/'records'/f"{result['case_id']}.json", result)
                if result['success']:
                    write_json(cache_root/(result['input_signature']+'.json'), result)
                finished += 1
                if finished % 25 == 0:
                    exports(directory)
                print(f'{finished}/{len(jobs)} committed', flush=True)
        try:
            coordinate_cases(jobs, lambda i: execute(indices[jobs[i]['case_id']]), effective, event, lambda: None)
            for row in rows:
                if row['alias_of']:
                    base = read(directory/'records'/f"{row['alias_of']}.json")
                    alias = dict(base, **row, cached=True, runtime_seconds=None, attempt_id=attempt['id'])
                    write_json(directory/'records'/f"{row['case_id']}.json", alias)
            attempt['status'] = 'finished'
        except BaseException:
            attempt['status'] = 'interrupted'
            raise
        finally:
            attempt['application_wall_seconds'] = time.perf_counter()-start
            attempt['finished_at'] = datetime.now(timezone.utc).isoformat()
            write_json(manifest_path, manifest)
            exports(directory)
        return report(directory)


def report(directory):
    directory = Path(directory)
    manifest = read(directory/'campaign.json')
    data = frame(directory)
    attempt = manifest['attempts'][-1]
    current = data[data.attempt_id == attempt['id']] if not data.empty else data
    runtimes = current.runtime_seconds.dropna().tolist() if not current.empty else []
    wall = attempt['application_wall_seconds']
    verification = verify(directory)
    summary = dict(planned=manifest['planned'], completed=int(data.success.sum()) if not data.empty else 0,
                   failed=int((~data.success).sum()) if not data.empty else 0,
                   cached=int(current.cached.sum()) if not current.empty else 0,
                   actual_cpu_utilization=None, slurm_elapsed_seconds=None, peak_memory_bytes=None,
                   application_wall_seconds=wall, sum_energyplus_runtime_seconds=sum(runtimes),
                   mean_runtime_seconds=statistics.mean(runtimes) if runtimes else None,
                   median_runtime_seconds=statistics.median(runtimes) if runtimes else None,
                   max_runtime_seconds=max(runtimes) if runtimes else None,
                   runtime_percentiles_seconds={str(q): float(pd.Series(runtimes).quantile(q)) for q in (0.05,0.5,0.95)} if runtimes else {},
                   average_concurrency=sum(runtimes)/wall,
                   concurrency_efficiency_proxy=sum(runtimes)/wall/attempt['effective_workers'],
                   simulations_per_minute=60*len(runtimes)/wall,
                   retained_bytes=sum(p.stat().st_size for p in directory.rglob('*') if p.is_file() and not p.is_symlink()),
                   raw_output_root=str(directory/'cases'), verification=verification,
                   attempt=attempt, computationally_valid=verification['complete'], physically_validated=False,
                   suspicious_cases=[], results_by_factor={})
    if not data.empty:
        for factor in ('city','house','wall','window','wwr','orient','attic'):
            columns = [k for k in VARIABLES if k in data]
            summary['results_by_factor'][factor] = json.loads(data.groupby(factor, dropna=False)[columns].agg(['count','mean','min','max']).to_json()) if columns else {}
        for _, row in data.iterrows():
            if row.success and (row.get('supply_air_heating_j',0) < 1 or row.get('supply_air_cooling_j',0) < 1 or row.get('warning_count',0)):
                summary['suspicious_cases'].append(dict(case_id=row.case_id, reason='near-zero annual load or EnergyPlus warnings', warning_count=row.get('warning_count',0)))
    accounting_path = directory/'slurm_accounting.json'
    if accounting_path.exists():
        measured = read(accounting_path)
        summary['peak_memory_bytes'] = measured['peak_memory_bytes']
        summary['slurm_elapsed_seconds'] = measured['slurm_elapsed_seconds']
        if measured.get('total_cpu'):
            duration = measured['total_cpu']
            days, clock = duration.split('-') if '-' in duration else ('0',duration)
            parts = [float(x) for x in clock.split(':')]
            seconds = int(days)*86400 + sum(v*60**i for i,v in enumerate(reversed(parts)))
            summary['actual_cpu_utilization'] = seconds/(measured['slurm_elapsed_seconds']*measured['allocated_cpus'])
            summary['cpu_utilization_source'] = 'sacct TotalCPU / (ElapsedRaw * AllocCPUS)'
    write_json(directory/'campaign_report.json', summary)
    return summary
