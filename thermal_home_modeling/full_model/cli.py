"""Command line interface for the complete private house model."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import signal

from thermal_home_modeling.utilities.files import write_json
from .design import Source, CATALOG_REVISION, enumerate_cases, pilot, save_selection, load_selection
from .model import engine, generate
from .campaign import run, verify, exports, campaign_lock, report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('audit','design','sample','generate','validate','run','verify','recover','resume','report','submission','accounting'))
    p.add_argument('--archive', type=Path, default=os.environ.get('THM_BUILDER_ARCHIVE'))
    p.add_argument('--catalog', type=Path, default=Path(__file__).resolve().parents[2]/f'catalogs/revisions/{CATALOG_REVISION}/catalog.json')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--selection', type=Path)
    p.add_argument('--study', choices=('main','remodel'), default='main')
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--count', type=int)
    p.add_argument('--workers', default='auto')
    p.add_argument('--eplus', default=os.environ.get('ENERGYPLUS_EXE','energyplus'))
    p.add_argument('--job-id')
    p.add_argument('--benchmark', action='store_true')
    p.add_argument('--fresh', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    a = p.parse_args(argv)
    try:
        if a.count is not None and a.count < 1:
            raise ValueError('count must be positive')
        if a.action in ('verify','recover','report'):
            with campaign_lock(a.output):
                if a.action == 'recover':
                    exports(a.output)
                result = report(a.output) if a.action == 'report' else verify(a.output)
            print(json.dumps(result, indent=2))
            return 0 if result.get('complete',result.get('computationally_valid',False)) else 1
        if a.action == 'accounting':
            from .validation import accounting
            print(json.dumps(accounting(a.output, a.job_id), indent=2))
            return 0
        if a.action == 'submission':
            from .validation import submission
            print(submission(a.output))
            return 0
        if a.archive is None:
            raise ValueError('Set THM_BUILDER_ARCHIVE or pass --archive with the audited private v3.7 zip')
        source = Source(a.archive, a.catalog)
        if a.action == 'audit':
            from .validation import audit
            audit(source, a.output)
            print(a.output)
        elif a.action == 'design':
            counts, aliases = Counter(), 0
            for row in enumerate_cases(source, a.study):
                counts[row['city']] += 1
                aliases += bool(row['alias_of'])
            expected = 414720 if a.study == 'main' else 12528
            if sum(counts.values()) != expected:
                raise ValueError('Full design count differs from approved design')
            result = dict(source.provenance(), study=a.study, count=expected, by_city=counts, aliases=aliases, simulation_requests=expected-aliases)
            if not a.dry_run:
                write_json(a.output, result)
            print(json.dumps(result, indent=2))
        elif a.action == 'sample':
            rows = pilot(source, a.seed) if a.study == 'main' else list(enumerate_cases(source,'remodel'))
            if a.benchmark:
                from .design import case, WALLS
                rows = [case(source,c,h,wall,win,wwr,orient,source.attics[c][level])
                        for c in source.hb.CITIES for h in source.hb.HOUSES
                        for wall,win,wwr,orient,level in [('W3','Dual 366',19,0,0),('W13','Triple 180 + dividers',60,135,3)]]
            if a.count:
                rows = rows[:a.count]
            print(json.dumps(save_selection(source, a.output, rows, seed=a.seed, algorithm='benchmark-six-climate-extremes-v1' if a.benchmark else 'paired-balanced-v1' if a.study == 'main' else 'remodel-source-v1'), indent=2))
        elif a.action == 'validate':
            from .validation import validate
            validate(source, a.output, a.eplus, a.workers)
        else:
            if a.action == 'resume':
                a.selection = a.output
            if a.selection is None:
                raise ValueError('Supply --selection')
            _, rows = load_selection(source, a.selection)
            if a.action == 'generate':
                for row in rows[:a.count or 6]:
                    generate(source, row, a.output/row['case_id'], engine(a.eplus), a.output/'weather')
            elif a.action in ('run','resume'):
                def interrupted(signum, frame):
                    raise KeyboardInterrupt(f'Signal {signum}; active cases retain raw outputs')
                signal.signal(signal.SIGTERM, interrupted)
                signal.signal(signal.SIGUSR1, interrupted)
                result = run(source,a.selection,a.output,a.eplus,a.workers,a.fresh)
                print(json.dumps(result,indent=2))
                return 0 if result['computationally_valid'] else 1
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        p.exit(2, f'full-model: {exc}\n')
