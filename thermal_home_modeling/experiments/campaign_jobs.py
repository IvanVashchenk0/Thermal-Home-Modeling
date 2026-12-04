"""Durable local CLI campaign jobs protected by a file lock."""
from dataclasses import replace
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from thermal_home_modeling.catalogs.workbook import load_catalog
from thermal_home_modeling.config.mvp_config import MVPPaths
from thermal_home_modeling.config.settings import Settings
from thermal_home_modeling.energyplus.installation import detect_energyplus
from thermal_home_modeling.energyplus.residential_model import load_v0_configuration
from thermal_home_modeling.experiments.residential import prepare_residential_cases, run_residential_batch
from thermal_home_modeling.experiments.residential_progress import CampaignStop
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.storage.residential_submission import resume_inputs
from thermal_home_modeling.storage.residential_campaign import MANIFEST_VERSION, check_artifacts, read_manifest
from thermal_home_modeling.utilities.files import write_json
from thermal_home_modeling.errors import ConfigurationError


def submit_campaign(cases, *, mode='parallel', workers=4, reuse=True, experiment=None,
                    settings=None, installation=None, paths=None, catalog=None, mappings=None,
                    assumptions=None, parent_batch=None):
    settings=settings or Settings.from_env()
    installation=installation or detect_energyplus(settings.energyplus_exe)
    paths=paths or MVPPaths.default()
    catalog=catalog or load_catalog()
    dm,da=load_v0_configuration();mappings=mappings or dm;assumptions=assumptions or da
    plans=prepare_residential_cases(cases,catalog,mappings,assumptions,installation,paths,reuse=False)
    if not plans: raise ConfigurationError('No valid cases to submit')
    job=paths.output/'jobs'/('job_'+uuid4().hex)
    job.mkdir(parents=True,exist_ok=False)
    batch=paths.output/'batches'/('residential_'+uuid4().hex)
    request={'schema_version':1,'cases':[p['case'].to_dict() for p in plans],
             'input_signatures':[p['signature'] for p in plans], 'mode':mode,'workers':workers,'reuse':reuse,
             'input_root':str(paths.input.resolve()),'output_root':str(paths.output.resolve()),
             'energyplus_exe':str(installation.executable),'timeout_seconds':settings.timeout_seconds,
             'checkpoint_interval':settings.checkpoint_interval,'progress_interval':settings.progress_interval,
             'cache_validation_workers':settings.cache_validation_workers,
             'experiment':experiment,'parent_batch':parent_batch,'batch_directory':str(batch.resolve())}
    for name,obj in [('request',request),('catalog',catalog),('mappings',mappings),('assumptions',assumptions)]:
        write_json(job/(name+'.json'),obj)
    write_json(job/'status.json',{'state':'queued','job_directory':str(job),'batch_directory':str(batch),
                                 'submitted_at':datetime.now(timezone.utc).isoformat(),'total':len(plans)})
    try:
        with (job/'worker.log').open('ab') as log:
            process=subprocess.Popen([sys.executable,'-m','thermal_home_modeling.experiments.campaign_jobs',str(job.resolve())],
                cwd=Path(__file__).resolve().parents[2],stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                start_new_session=True,close_fds=True)
        if isinstance(process.pid,int):
            write_json(job/'launcher.json',{'pid':process.pid})
    except OSError as exc:
        write_json(job/'status.json',{'state':'failed','error':str(exc),'batch_directory':str(batch)})
        raise
    return job


def submit_resume(batch, **options):
    batch=Path(batch)
    manifest=read_manifest(batch)
    if manifest.get("schema_version") == MANIFEST_VERSION:
        check_artifacts(batch, manifest)
    cases=resume_inputs(batch, manifest)
    return submit_campaign(cases,catalog=json.loads((batch/'catalog_snapshot.json').read_text()),
        mappings=json.loads((batch/'mapping_snapshot.json').read_text()),assumptions=json.loads((batch/'assumptions_snapshot.json').read_text()),
        experiment=json.loads((batch/'experiment.json').read_text()) if (batch/'experiment.json').exists() else None,
        parent_batch=manifest['batch_id'],**options)


def retry_job(job, **options):
    """Recover even a worker that stopped before creating its batch manifest."""
    job=Path(job)
    state=job_status(job)
    if state['state'] in ('queued','running'):
        raise ConfigurationError('Stop the existing worker before resuming its job')
    request=json.loads((job/'request.json').read_text())
    batch=Path(request['batch_directory'])
    if (batch/'batch_manifest.json').exists():
        return submit_resume(batch,**options)
    cases=[ResidentialInput(**{**row,'weather_file':Path(row['weather_file'])}) for row in request['cases']]
    return submit_campaign(cases,catalog=json.loads((job/'catalog.json').read_text()),
        mappings=json.loads((job/'mappings.json').read_text()),assumptions=json.loads((job/'assumptions.json').read_text()),
        experiment=request.get('experiment'),parent_batch=request.get('parent_batch'),**options)


def job_status(job):
    job=Path(job)
    state=json.loads((job/'status.json').read_text())
    if state.get('state')=='queued' and (job/'launcher.json').exists():
        pid=json.loads((job/'launcher.json').read_text())['pid']
        try: os.kill(pid,0)
        except ProcessLookupError:
            state={**state,'state':'interrupted','error':'Worker exited before initialization; retry its saved job.'}
        except PermissionError:
            pass
    # A crashed worker releases the kernel lock; don't leave a permanent "running" badge.
    if state.get('state')=='running':
        with (job/'worker.lock').open('a+') as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                state={**state,'state':'interrupted','error':'Worker exited without finalizing; resume its saved campaign.'}
                fcntl.flock(lock,fcntl.LOCK_UN)
    if state.get('state') == 'running':
        progress = Path(state['batch_directory']) / 'progress.json'
        if progress.is_file():
            data = json.loads(progress.read_text())
            state.update(completed=data['completed_configurations'], total=data['total_configurations'],
                         running=data['active_workers'], successful=data['completed_configurations']-data['failed_simulations'],
                         failed=data['failed_simulations'], cached=data['cached_configurations'],
                         elapsed_seconds=data['elapsed_seconds'], heartbeat_at=data['last_updated_at'],
                         new_successful_simulations_per_minute=(
                             60 * data['new_successful_simulations'] / data['elapsed_seconds'] if data['elapsed_seconds'] else 0
                         ), estimated_remaining_seconds=data['estimated_remaining_execution_seconds'], progress=data)
    return state


def run_job(job):
    job=Path(job).resolve()
    with (job/'worker.lock').open('a+') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return 2
        initial=json.loads((job/'status.json').read_text())
        if initial.get('state') not in ('queued',):
            return 2  # Resume creates a new attempt; never overwrite an old campaign.
        request=json.loads((job/'request.json').read_text())
        state={**initial,'state':'running','pid':os.getpid(),'started_at':datetime.now(timezone.utc).isoformat()}
        write_json(job/'status.json',state)
        started=time.perf_counter()
        try:
            settings=replace(Settings.from_env(**{key: request.get(key) for key in (
                                 "checkpoint_interval", "progress_interval", "cache_validation_workers"
                             )}),
                             energyplus_exe=request["energyplus_exe"], timeout_seconds=request["timeout_seconds"])
            installation=detect_energyplus(settings.energyplus_exe)
            paths=MVPPaths(Path(request['input_root']),Path(request['output_root']))
            catalog=json.loads((job/'catalog.json').read_text());mappings=json.loads((job/'mappings.json').read_text());assumptions=json.loads((job/'assumptions.json').read_text())
            cases=[ResidentialInput(**{**row,'weather_file':Path(row['weather_file'])}) for row in request['cases']]
            with CampaignStop(lambda: (job/'stop_requested').exists()) as stop:
                outcome=run_residential_batch(cases,mode=request['mode'],workers=request['workers'],reuse=request['reuse'],
                    settings=settings,installation=installation,paths=paths,catalog=catalog,mappings=mappings,assumptions=assumptions,
                    batch_directory=request['batch_directory'],experiment=request['experiment'],parent_batch=request['parent_batch'],
                    stop=stop,expected_signatures=request['input_signatures'])
            state.update(state='complete' if not outcome.summary['failed'] else 'complete_with_failures',summary=outcome.summary,running=0)
            return_code=0 if not outcome.summary['failed'] else 1
        except BaseException as exc:
            state.update(state='interrupted' if isinstance(exc,KeyboardInterrupt) else 'failed',error=f'{type(exc).__name__}: {exc}',running=0)
            return_code=1
        state.update(finished_at=datetime.now(timezone.utc).isoformat(),elapsed_seconds=time.perf_counter()-started)
        write_json(job/'status.json',state)
        return return_code


if __name__=='__main__':
    raise SystemExit(run_job(sys.argv[1]))
