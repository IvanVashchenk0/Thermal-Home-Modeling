"""Research audit, independent same-engine reference, and measured submission sizing."""
import csv
import json
from pathlib import Path
import subprocess

import pandas as pd

from thermal_home_modeling.energyplus.runner import EnergyPlusRunner
from thermal_home_modeling.utilities.files import file_digest, write_json
from .design import case, save_selection, WALLS
from .model import engine, generate, objects, add_outputs, parse, VARIABLES
from .campaign import run


def audit(source, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    hb = source.hb
    rows = []
    for city, values in hb.CITIES.items():
        for key, value in values.items():
            rows.append(dict(category='city', normalized_id=city.lower().replace(' ','_'), input=key, value=value,
                             source='CITIES; Cities and Foundations tabs'))
        rows.append(dict(category='attic', normalized_id=city.lower().replace(' ','_'), input='eligible_r_ip', value=source.attics[city], source='Cities!K6:N11'))
    for house, value in hb.HOUSES.items():
        rows.append(dict(category='house', normalized_id=house, input='stories, floor_area_ft2, bedrooms', value=value, source='HOUSES; Houses!A6:F11'))
    for wall in hb.WALLS:
        rows.append(dict(category='wall', normalized_id=wall, input='material properties SI', value=hb.WALLS[wall], source='WALLS; EnergyPlus Layers and IDF Text'))
    for window, value in hb.WINDOWS.items():
        rows.append(dict(category='window', normalized_id=window.lower().replace(' + dividers','').replace('dual ','dual_pane_').replace('triple ','triple_pane_').replace(' ','_'), input='U_IP, SHGC, panes, stand-in coating', value=value, source='WINDOWS; Windows!A7:E12'))
    # Capture every emitted object and field for the six baseline models as an exact resolved crosswalk.
    for city in hb.CITIES:
        text, _, _ = hb.build_state(city,'1M','0','19',hb.code_state(city))
        for obj in objects(text):
            rows.append(dict(category='idf_object', normalized_id=city, input=obj[0], value=obj[1:], source='unmodified v3.7 build_state / build_idf'))
    import ast
    sensitivity_tree = ast.parse(source.members['house_idf_builder/sensitivity_batch.py'])
    sensitivity = {node.targets[0].id: ast.unparse(node.value) for node in sensitivity_tree.body
                   if isinstance(node,ast.Assign) and isinstance(node.targets[0],ast.Name)}
    write_json(output/'input_mapping.json', dict(source=source.provenance(), mapping=rows,
        fixed_inputs=extract_defaults(source), sensitivity_design=sensitivity,
        build_idf_signature=str(__import__('inspect').signature(hb.build_idf)),
        foundation_methods=hb.FND_METHODS, window_methods=hb.WIN_METHODS))
    with (output/'input_mapping.csv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=('category','normalized_id','input','value','source'))
        writer.writeheader()
        writer.writerows({**r,'value':json.dumps(r['value'],sort_keys=True)} for r in rows)
    (output/'model_audit.md').write_text('''# Full-model v3.7 research audit

The expanded design uses all twelve study walls and twelve simple-glazing windows in every city. It enumerates 414,720 configurations. The workbook's 115,200 planning count applies older wall and pane filters and interpolated dividers. The remodel design contains 12,528 result rows, including 144 references to unchanged as-is cases. Sensitivity remains a separate source design with 552 runs.

## Model features and differences from Residential V0

- Six house types include 2S/2M/2L. Footprints use aspect ratio 1.5625, 9 ft ceilings, and one zone per story. V0 uses a provisional 5:3 rectangle and 8 ft ceilings.
- A ventilated gabled attic has a 4:12 roof, paired ceiling constructions, and explicit insulation. City eligibility comes from Cities K:N. R-70 works through the builder API despite its absence from the GUI.
- Walls use v3.7's equivalent layers, exterior XPS where specified, and SIP/ICF constructions. W10 belongs to the older catalog and is excluded from the expanded study. W0/W0F serve remodel cases. The W13 OSB discrepancy and rounded material values remain research review items.
- Twelve whole-window simple-glazing products use six U/SHGC pairs and six divider SHGC adjustments. The source's layer-by-layer and Marvin product methods remain available in the private builder. The main study selects simple glazing. Manufacturer values and the operator/picture split retain their workbook provisional status.
- Phoenix and Memphis use Kiva slabs. Four cities use conditioned Kiva basements, with 8 ft height and 1 ft above grade. Basement loads are included even though the builder marks the basement outside reported total floor area. V0's imposed 18 C slab boundary is replaced by the source model's soil calculation.
- Heating/cooling use continuous 72 F / 75 F setpoints, ideal loads per conditioned zone, daily occupancy and equipment profiles, IECC internal gains, ACH50-derived effective leakage area, attic infiltration, and ASHRAE 62.2 mechanical ventilation. Minneapolis and Grand Forks apply 65% sensible heat recovery through the source airflow reduction method. These assumptions differ from V0 and need physical review.
- The six archive EPWs are TMYx 2011–2025. V0 uses TMY3. Washington DC changes from Dulles 724030 to Reagan 724050. Every weather file has its own saved content hash.
- City-specific foundations are fixed main-study parameters. Additional same-city foundation controls belong to validation. Remodel states preserve city and house leakage, projects, ventilation trigger, and v3.7 air-sealing/re-side factors.

## Research status

Attic cells are the authoritative level list. The workbook records a team decision and also retains an older open-decision reminder. House footprints, conditioned basement conventions, product properties, and W13 construction need advisor review. Successful EnergyPlus and integrity checks establish computational validity. Physical validation requires review of these assumptions and measured or independently validated reference data.
''')


def extract_defaults(source):
    # Every sensitivity baseline is recorded directly from the implementation for audit.
    import ast
    tree=ast.parse(source.members['house_idf_builder/house_idf_builder.py'])
    values={}
    for node in ast.walk(tree):
        if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='SV' and len(node.args)==2:
            values[ast.literal_eval(node.args[0])]=ast.unparse(node.args[1])
    return values


def validate(source, output, executable, workers='auto'):
    output=Path(output).resolve()
    info=engine(executable)
    rows=[]
    for i,city in enumerate(source.hb.CITIES):
        house=list(source.hb.HOUSES)[i]
        rows.append(case(source,city,house,WALLS[i*2],source.hb.STUDY_WINDOWS[i*2],(5,19,32,46,60,19)[i],(i%4)*45,source.attics[city][2]))
    save_selection(source,output/'selection',rows,algorithm='six-climate-matched-v1')
    summary=run(source,output/'selection',output/'integrated',executable,workers)
    comparisons=[]
    foundation_comparisons=[]
    warning_comparisons=[]
    geometry_comparisons=[]
    for row in rows:
        city=row['city']
        st=source.state(row)
        # Independently call build_idf, without the adapter or build_state helper.
        original,_,_=source.hb.build_idf(city=city,house=row['house'],wall=row['wall'],window=row['window'],
            win_method='Simple glazing',fnd_method=source.hb.CITIES[city]['fnd'],fnd_R=st['fndR'],edge_ft=st['edge'],
            orient=str(row['orient']),wwr=str(row['wwr']),attic=str(row['attic']),
            sens=dict(ach50=st['ach'],mech_vent=st['vent'],hrv_eff=st['hrv']))
        indexed=json.loads((output/'integrated/records'/f"{row['case_id']}.json").read_text())
        model=Path(indexed['model_directory'])
        if original != (model/'original.idf').read_text():
            raise ValueError('Original reference and adapter model differ')
        reference=output/'reference'/row['case_id']
        reference.mkdir(parents=True)
        # Run the original 26.1 model with 26.2 to empirically test direct compatibility.
        (reference/'original.idf').write_text(add_outputs(original))
        wx=source.weather(city,output/'weather')
        execution=EnergyPlusRunner((info['path'],)).run(reference/'original.idf',wx,reference/'raw')
        if not execution.success:
            raise ValueError(f'Original model rejected on 26.2: {execution.error_message}')
        original_err=(reference/'raw/eplusout.err').read_text(errors='replace')
        final_err=(Path(indexed['raw_directory'])/'eplusout.err').read_text(errors='replace')
        warning_comparisons.append(dict(city=city,original_err=original_err,final_err=final_err,
            original_warning_lines=[x for x in original_err.splitlines() if '** Warning **' in x],
            final_warning_lines=[x for x in final_err.splitlines() if '** Warning **' in x]))
        geometry_comparisons.append(dict(city=city,original=geometry_summary(original),
            final=geometry_summary((model/'final.idf').read_text())))
        baseline=parse(reference/'raw',json.loads((model/'resolved.json').read_text())['conditioned_system_keys'])
        for metric in VARIABLES:
            a,b=baseline[metric],indexed[metric]
            comparisons.append(dict(city=city,house=row['house'],metric=metric,original_26_1_on_26_2_j=a,
                                    transitioned_on_26_2_j=b,absolute_difference_j=abs(b-a),
                                    percentage_difference=100*(b-a)/a if a else None,
                                    geometry_constructions_schedules_match=physical_objects(original)==physical_objects((model/'final.idf').read_text())))
        # Same-city insulation treatment. A newly insulated slab also needs nonzero depth.
        control = output/'foundation_controls'/row['case_id']
        foundation_r = 10 if st['fndR'] == 0 else 0
        edge_ft = 2 if city == 'Phoenix' else st['edge']
        resolved = generate(source,row,control/'model',info,output/'weather',foundation_r=foundation_r,foundation_edge_ft=edge_ft)
        execution = EnergyPlusRunner((info['path'],)).run(control/'model/final.idf',wx,control/'raw')
        if not execution.success:
            raise ValueError(execution.error_message)
        changed = parse(control/'raw',resolved['conditioned_system_keys'])
        write_json(control/'result.json',dict(execution=execution.__dict__,metrics=changed,
            source_case_id=row['case_id'],baseline_foundation_r=st['fndR'],control_foundation_r=foundation_r,baseline_edge_ft=st['edge'],control_edge_ft=edge_ft))
        for metric in VARIABLES:
            a,b=indexed[metric],changed[metric]
            foundation_comparisons.append(dict(city=city,house=row['house'],metric=metric,baseline_foundation_r=st['fndR'],
                control_foundation_r=foundation_r,baseline_edge_ft=st['edge'],control_edge_ft=edge_ft,baseline_j=a,control_j=b,absolute_difference_j=abs(b-a),percentage_difference=100*(b-a)/a if a else None))
    write_json(output/'warning_comparison.json',warning_comparisons)
    write_json(output/'geometry_comparison.json',geometry_comparisons)
    pd.DataFrame(foundation_comparisons).to_csv(output/'foundation_controls.csv',index=False)
    pd.DataFrame(comparisons).to_csv(output/'matched_comparison.csv',index=False)
    write_json(output/'validation.json',dict(integrated=summary, comparisons=comparisons,
        historical_numerical_results_available=False,reference='unmodified v3.7 build_idf using same 26.2 engine and TMYx weather',
        passed=all(r['geometry_constructions_schedules_match'] and r['absolute_difference_j'] <= max(1,abs(r['original_26_1_on_26_2_j'])*1e-8) for r in comparisons)))

    saved = json.loads((output/'validation.json').read_text())
    if not saved['passed']:
        raise ValueError('Matched validation exceeded numerical or structural tolerances')


def geometry_summary(text):
    import math
    areas = {}
    zones = []
    for obj in objects(text):
        if obj[0].lower() == 'zone':
            zones.append(obj[1])
        if obj[0].lower() != 'buildingsurface:detailed':
            continue
        vertices = [tuple(float(v) for v in obj[i:i+3]) for i in range(12,len(obj),3)]
        cross = [0.0,0.0,0.0]
        for a,b in zip(vertices,vertices[1:]+vertices[:1]):
            cross[0] += a[1]*b[2]-a[2]*b[1]
            cross[1] += a[2]*b[0]-a[0]*b[2]
            cross[2] += a[0]*b[1]-a[1]*b[0]
        key = obj[4]+' / '+obj[2]
        areas[key] = areas.get(key,0)+math.sqrt(sum(v*v for v in cross))/2
    return dict(zones=zones,surface_area_m2_by_zone_and_type=areas)


def physical_objects(text):
    result = []
    for obj in objects(text):
        if obj[0].lower().startswith('output') or obj[0].lower() == 'version':
            continue
        while obj[-1] == '':
            obj.pop()
        result.append(obj)
    return result


def submission(directory):
    directory=Path(directory)
    report=json.loads((directory/'campaign_report.json').read_text())
    if not report['computationally_valid'] or report['cached'] or not report['max_runtime_seconds']:
        raise ValueError('Sizing requires a fresh, verified benchmark')
    accounting=directory/'slurm_accounting.json'
    if not accounting.exists():
        raise ValueError('Supply slurm_accounting.json with measured peak_memory_bytes and slurm_elapsed_seconds from the Talon benchmark')
    measured=json.loads(accounting.read_text())
    peak=int(measured['peak_memory_bytes'])
    elapsed=float(measured['slurm_elapsed_seconds'])
    if peak <= 0 or elapsed <= 0 or not report['attempt']['slurm_job_id']:
        raise ValueError('Valid Talon measurements required')
    import math
    workers=report['attempt']['effective_workers']
    memory_mb=math.ceil(peak*2/1024**2)
    minutes=math.ceil(max(elapsed,report['application_wall_seconds'])*4320/report['completed']*2/60)+10
    storage=math.ceil(report['retained_bytes']/report['completed']*4320*1.5)
    return f'# Estimated persistent storage required: {storage} bytes\nsbatch --cpus-per-task={workers} --mem={memory_mb}M --time={minutes} scripts/talon_full_model.sbatch --selection "$THM_PILOT_SELECTION" --output "$THM_FULL_OUTPUT_ROOT/pilot"'


def accounting(directory, job_id=None):
    """Collect observed scheduler measurements after the benchmark exits."""
    directory = Path(directory)
    campaign = json.loads((directory/'campaign.json').read_text())
    job_id = job_id or campaign['attempts'][-1]['slurm_job_id']
    if not job_id or not str(job_id).isdigit():
        raise ValueError('A numeric completed Slurm job ID is required')
    raw = subprocess.check_output(['sacct','-j',str(job_id),'--parsable2','--units=K',
        '--format=JobIDRaw,State,ElapsedRaw,MaxRSS,TotalCPU,AllocCPUS'], text=True)
    (directory/'sacct.txt').write_text(raw)
    rows = list(csv.DictReader(raw.splitlines(), delimiter='|'))
    job = next(r for r in rows if r['JobIDRaw'] == str(job_id))
    if job['State'] != 'COMPLETED':
        raise ValueError('Completed successful benchmark required for sizing')
    def memory(value):
        value = value.strip()
        if not value:
            return 0
        factors = {'K':1024,'M':1024**2,'G':1024**3,'T':1024**4}
        return int(float(value[:-1])*factors[value[-1]]) if value[-1] in factors else int(float(value)*1024)
    result = dict(job_id=str(job_id), peak_memory_bytes=max(memory(r['MaxRSS']) for r in rows),
                  slurm_elapsed_seconds=int(job['ElapsedRaw']), total_cpu=job['TotalCPU'],
                  allocated_cpus=int(job['AllocCPUS']), measurement_source='Slurm sacct MaxRSS and elapsed', raw_rows=rows)
    write_json(directory/'slurm_accounting.json',result)
    return result
