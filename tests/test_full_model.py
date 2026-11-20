"""Regression checks for full-model research identity, design, and metric scope."""
from collections import Counter
import csv
import json
from pathlib import Path
import sqlite3

import pytest

from thermal_home_modeling.full_model.design import Source, CATALOG_REVISION, enumerate_cases, pilot, save_selection, load_selection
from thermal_home_modeling.full_model.model import add_outputs, objects, parse, VARIABLES


@pytest.fixture(scope='module')
def source():
    archive=Path.home()/'Downloads/house_idf_builder_v3.7.zip'
    if not archive.exists():
        pytest.skip('Private audited v3.7 archive required')
    return Source(archive,Path(__file__).resolve().parents[1]/f'catalogs/revisions/{CATALOG_REVISION}/catalog.json')


def test_counts_and_attic_eligibility(source):
    counts=Counter()
    for row in enumerate_cases(source):
        assert row['attic'] in source.attics[row['city']]
        counts[row['city']]+=1
    assert set(counts.values())=={69120}
    assert sum(counts.values())==414720
    remodel=list(enumerate_cases(source,'remodel'))
    assert len(remodel)==12528
    assert sum(bool(r['alias_of']) for r in remodel)==144
    assert len({r['case_id'] for r in remodel})==12528


def test_pilot_balance_and_pairs(source):
    rows=pilot(source)
    assert len(rows)==len({r['case_id'] for r in rows})==4320
    assert rows==pilot(source)
    assert rows!=pilot(source,43)
    for city in source.hb.CITIES:
        selected=[r for r in rows if r['city']==city]
        for field,expected in [('house',120),('wall',60),('window',60),('wwr',144),('orient',180),('attic',180)]:
            assert set(Counter(r[field] for r in selected).values())=={expected}
    # Every case has both a window-only and a wall-only contrast.
    for r in rows:
        same=[x for x in rows if all(x[k]==r[k] for k in ('city','house','wwr','orient','attic'))]
        assert any(x['wall']==r['wall'] and x['window']!=r['window'] for x in same)
        assert any(x['window']==r['window'] and x['wall']!=r['wall'] for x in same)


def test_resume_checksum_and_identity(source,tmp_path):
    out=tmp_path/'selection'
    save_selection(source,out,pilot(source)[:4],seed=42)
    assert len(load_selection(source,out)[1])==4
    with (out/'selected_cases.csv').open('a') as f:
        f.write('\n')
    with pytest.raises(ValueError,match='checksum'):
        load_selection(source,out)


def test_r70_and_basement_systems(source):
    from thermal_home_modeling.full_model.model import conditioned_keys
    text,_,_=source.hb.build_idf(city='Boston',house='2M',attic='70')
    assert 'Attic Insulation R70' in text
    assert conditioned_keys(text)==['Story 1 Ideal Loads','Story 2 Ideal Loads','Basement Ideal Loads']
    assert 'Attic Ideal Loads' not in text


def test_output_requests_are_idempotent():
    text='Version,26.2;'
    assert add_outputs(add_outputs(text))==add_outputs(text)
    requested=[o for o in objects(add_outputs(text)) if o[0]=='Output:Variable']
    assert {o[2] for o in requested}==set(VARIABLES.values())


def test_multizone_sql_preserves_metric_families(tmp_path):
    with sqlite3.connect(tmp_path/'eplusout.sql') as c:
        c.executescript('''CREATE TABLE EnvironmentPeriods(EnvironmentPeriodIndex INTEGER, EnvironmentType INTEGER);
        INSERT INTO EnvironmentPeriods VALUES(1,3);
        CREATE TABLE ReportDataDictionary(ReportDataDictionaryIndex INTEGER, Name TEXT, ReportingFrequency TEXT, IsMeter INTEGER, KeyValue TEXT, Units TEXT, Type TEXT);
        CREATE TABLE Time(TimeIndex INTEGER, EnvironmentPeriodIndex INTEGER, WarmupFlag INTEGER, SimulationDays INTEGER);
        INSERT INTO Time VALUES(1,1,NULL,365);
        CREATE TABLE ReportData(ReportDataDictionaryIndex INTEGER, TimeIndex INTEGER, Value REAL);''')
        n=0
        for key in ('STORY 1 IDEAL LOADS','BASEMENT IDEAL LOADS'):
            for name in VARIABLES.values():
                n+=1
                c.execute('INSERT INTO ReportDataDictionary VALUES(?,?,?,?,?,?,?)',(n,name,'Run Period',0,key,'J','Sum'))
                c.execute('INSERT INTO ReportData VALUES(?,?,?)',(n,1,n*3_600_000))
    result=parse(tmp_path,['Story 1 Ideal Loads','Basement Ideal Loads'])
    assert result['supply_air_heating_kwh']==6
    assert result['zone_heating_kwh']==10
    with pytest.raises(ValueError,match='unique'):
        parse(tmp_path,['Story 1 Ideal Loads','STORY 1 IDEAL LOADS'])


@pytest.mark.integration
def test_real_checkpoint_resume_corruption_and_recovery(source,tmp_path):
    import shutil
    from thermal_home_modeling.full_model.campaign import run,verify,exports
    executable=shutil.which('energyplus')
    if not executable:
        pytest.skip('Installed EnergyPlus 26.2 required')
    selection=tmp_path/'selection'
    save_selection(source,selection,[next(enumerate_cases(source))])
    batch=tmp_path/'batch'
    first=run(source,selection,batch,executable,workers='99')
    assert first['computationally_valid']
    assert first['attempt']['effective_workers']==1
    assert first['cached']==0
    resumed=run(source,selection,batch,executable)
    assert resumed['cached']==1
    assert resumed['computationally_valid']
    other=run(source,selection,tmp_path/'another-batch',executable)
    assert other['cached']==1
    assert other['computationally_valid']
    # A missing export is rebuilt from the authoritative index.
    (batch/'batch_results.csv').unlink()
    assert not verify(batch)['complete']
    exports(batch)
    assert verify(batch)['complete']
    # Energy tampering is rejected even when both export files are regenerated.
    path=next((batch/'records').glob('*.json'))
    record=json.loads(path.read_text());record['supply_air_heating_j']+=123
    path.write_text(json.dumps(record))
    exports(batch)
    assert not verify(batch)['complete']


@pytest.mark.integration
def test_failed_generation_keeps_an_indexed_failure(source,tmp_path,monkeypatch):
    import shutil
    from thermal_home_modeling.full_model import campaign
    executable=shutil.which('energyplus')
    if not executable:
        pytest.skip('Installed EnergyPlus 26.2 required')
    selection=tmp_path/'selection'
    save_selection(source,selection,[next(enumerate_cases(source))])
    def fail_generation(*args,**kwargs):
        raise ValueError('deliberate generation failure')
    monkeypatch.setattr(campaign,'generate',fail_generation)
    summary=campaign.run(source,selection,tmp_path/'batch',executable)
    assert summary['failed']==1
    assert not summary['computationally_valid']
    assert (tmp_path/'batch/batch_results.csv').exists()
    record=json.loads(next((tmp_path/'batch/records').glob('*.json')).read_text())
    assert record['error']=='ValueError: deliberate generation failure'
