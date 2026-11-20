"""Native physics, frozen selection and allocation regression coverage."""
import json
from pathlib import Path
import pytest
from thermal_home_modeling.energyplus.residential_native import build_idf,add_outputs,objects,conditioned_keys
from thermal_home_modeling.experiments.residential_native_design import native_count,native_cases,PILOT_SHA256
from thermal_home_modeling.utilities.files import file_digest


def test_native_factor_count():
    assert native_count()==414720
    from thermal_home_modeling.experiments.residential_native_design import enumerate_native_rows
    assert len({r['case_id'] for r in enumerate_native_rows()})==414720


def test_native_model_has_all_conditioned_systems():
    text,_,_=build_idf(city='Boston',house='2M',attic='70')
    assert ['Version','26.2'] in objects(text)
    assert 'Attic Insulation R70' in text
    assert conditioned_keys(text)==['Story 1 Ideal Loads','Story 2 Ideal Loads','Basement Ideal Loads']
    assert add_outputs(add_outputs(text))==add_outputs(text)


def test_frozen_pilot():
    path=Path('data/full_model/pilot/selected_cases.csv')
    if not path.exists():
        pytest.skip('Private original pilot manifest required')
    assert file_digest(path)==PILOT_SHA256
    cases=native_cases(path,'data/full_model/validated/weather')
    assert len(cases)==len({c.case_id for c in cases})==4320


def test_36_allocated_workers(monkeypatch):
    import thermal_home_modeling.experiments.mvp_batch as batch
    monkeypatch.setattr(batch,'available_cpus',lambda:36)
    assert batch.worker_limit('parallel',None,4320)==36
    assert batch.worker_limit('parallel',99,4320)==36
    assert batch.worker_limit('parallel',None,6)==6


def test_v0_input_serialization():
    from thermal_home_modeling.models.residential import ResidentialInput
    result=ResidentialInput('phoenix',Path('test.epw')).to_dict()
    assert set(result)=={'city_id','weather_file','house_id','wall_id','attic_r_ip','orientation_deg'}


@pytest.mark.integration
def test_saved_native_reference_equivalence():
    from thermal_home_modeling.energyplus.residential_model import generate_residential_model
    from thermal_home_modeling.full_model.validation import physical_objects
    from thermal_home_modeling.experiments.residential import run_residential_batch
    from thermal_home_modeling.storage.residential_integrity import verify_batch
    reference=Path('data/full_model/validated')
    if not reference.exists():
        pytest.skip('Saved private v3.7 reference cases required')
    cases=native_cases(reference/'selection/selected_cases.csv',reference/'weather')
    for case in cases:
        text=generate_residential_model(case,{}, {}, {},'26.2.0')
        old=(reference/'reference'/case.case_id/'original.idf').read_text()
        assert physical_objects(text)==physical_objects(old)


def test_native_generation_requires_no_archive_or_subprocess(monkeypatch):
    import subprocess
    import zipfile
    from thermal_home_modeling.models.residential import ResidentialInput
    from thermal_home_modeling.energyplus.residential_model import generate_residential_model
    def forbidden(*args, **kwargs):
        raise AssertionError('Native generation attempted an archive read or subprocess')
    monkeypatch.setattr(zipfile,'ZipFile',forbidden)
    monkeypatch.setattr(subprocess,'run',forbidden)
    case=ResidentialInput('boston',Path('unused.epw'),house_id='2M',model_kind='v37',attic_r_ip=70)
    text=generate_residential_model(case,{}, {}, {},'26.2.0')
    assert ['Version','26.2'] in objects(text)
