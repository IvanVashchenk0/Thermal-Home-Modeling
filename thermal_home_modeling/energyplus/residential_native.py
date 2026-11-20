"""Native 26.2 residential geometry and physics, derived from the audited v3.7 reference.

Only the simple-glazing research model is retained. Inputs live in the residential JSON catalog.
"""
import math
import re
import json
from pathlib import Path
_CONFIG = json.loads((Path(__file__).resolve().parents[2]/'catalogs/residential_v0_assumptions.json').read_text())['v37']
CITIES = _CONFIG['CITIES']
HOUSES = _CONFIG['HOUSES']
WALLS = _CONFIG['WALLS']
WINDOWS = _CONFIG['WINDOWS']
STUDY_WINDOWS = _CONFIG['STUDY_WINDOWS']
ORIENTS = _CONFIG['ORIENTS']
WWRS = _CONFIG['WWRS']
FT = _CONFIG['FT']
IN = _CONFIG['IN']
RSI = _CONFIG['RSI']
ASPECT = _CONFIG['ASPECT']
CEIL_FT = _CONFIG['CEIL_FT']
C_CONCRETE_R = _CONFIG['C_CONCRETE_R']

def code_fnd(city):
    values = CITIES[city]
    return values['fnd'], values['fndR'], values['edgeFt']


class IDF:

    def __init__(self):
        self.o = []

    def obj(self, t, fields):
        s = t + ',\n'
        for i, (v, c) in enumerate(fields):
            s += f"  {v}{(';' if i == len(fields) - 1 else ',')}{' ' * max(1, 30 - len(str(v)))}!- {c}\n"
        self.o.append(s)

    def hdr(self, t):
        self.o.append('!' + '=' * 70 + f'\n! {t}\n!' + '=' * 70 + '\n')

    def note(self, t):
        self.o.append(f'! {t}\n')

    def text(self):
        return ''.join(self.o)

def vtx(p):
    return f'{p[0]:.6f}, {p[1]:.6f}, {p[2]:.6f}'

def build_idf(city='Phoenix', house='1L', wall='W1', window='Dual 366', win_method='Simple glazing', fnd_method='Auto (city code)', fnd_R=None, edge_ft=None, f_factor=None, c_factor=None, orient='0', wwr='19', attic=None, bsmt_above_ft=1.0, sens=None):
    sens = dict(sens or {})
    SV = lambda k, d: sens.get(k, _CONFIG['operation'].get(k, d))
    C = CITIES[city]
    stories, area_ft2, beds = HOUSES[house]
    attic = int(attic or C['attic'])
    if fnd_method.startswith('Auto'):
        fnd_method, dR, dE = code_fnd(city)
        fnd_R = dR if fnd_R is None else fnd_R
        edge_ft = dE if edge_ft is None else edge_ft
    fnd_R = float(fnd_R or 0)
    edge_ft = float(edge_ft or 0)
    basement = fnd_method.startswith('Basement')
    kiva = 'Kiva' in fnd_method
    fc_bsmt = fnd_method == 'Basement - F/C-factor'
    if f_factor is None:
        f_factor = 0.73 if basement else 0.54 if fnd_R >= 10 and edge_ft >= 2 else 0.73
    if c_factor is None:
        c_factor = 1 / (C_CONCRETE_R + fnd_R)
    foot = area_ft2 / stories
    L = math.sqrt(foot * ASPECT) * FT
    W = math.sqrt(foot / ASPECT) * FT
    H = SV('ceil_ft', CEIL_FT) * FT
    HB = 8 * FT
    ztop = stories * H
    HA = W / 2 * 4 / 12
    HT = ztop + HA
    AREA = L * W
    PERIM = 2 * (L + W)
    vol_cond = AREA * H * stories + (AREA * HB if basement else 0)
    wwr_f = float(wwr) / 100
    zones = ['Living'] if stories == 1 else [f'Story {i + 1}' for i in range(stories)]
    cond = zones + (['Basement'] if basement else [])
    I = IDF()
    I.note(f'Thermal Home Modeling (Marvin) - test build, EnergyPlus 26.2, loads only (ideal loads)')
    I.note(f'City {city} | House {house} ({stories}-story, {area_ft2:,} sq ft, {beds} bedrooms) | Wall {wall} | Attic R-{attic}')
    I.note(f'Window {window} ({win_method}) | WWR {wwr}% | Orientation {orient} deg | Foundation {fnd_method}' + (f' R-{fnd_R:g}' if fnd_R else '') + (f', {edge_ft:g} ft' if edge_ft and (not basement) else ''))
    I.note(f"Weather: {C['epw']}\n")
    I.hdr('SIMULATION SETTINGS')
    I.obj('Version', [('26.2', 'Version Identifier')])
    I.obj('SimulationControl', [('No', 'Do Zone Sizing'), ('No', 'Do System Sizing'), ('No', 'Do Plant Sizing'), ('No', 'Run Sizing Periods'), ('Yes', 'Run Weather File Run Periods')])
    I.obj('Building', [(f'{city} {house}', 'Name'), (orient, 'North Axis {deg}'), ('Suburbs', 'Terrain'), ('0.04', 'Loads Tolerance'), ('0.4', 'Temperature Tolerance'), ('FullInteriorAndExterior', 'Solar Distribution'), ('25', 'Max Warmup Days'), ('6', 'Min Warmup Days')])
    I.obj('Timestep', [('6', 'Timesteps per Hour')])
    I.obj('GlobalGeometryRules', [('UpperLeftCorner', 'Starting Vertex'), ('Counterclockwise', 'Direction'), ('Relative', 'Coordinates')])
    I.obj('Site:Location', [(city, 'Name'), (C['lat'], 'Latitude'), (C['lon'], 'Longitude'), (C['tz'], 'Time Zone'), (C['elev'], 'Elevation {m}')])
    I.obj('RunPeriod', [('Annual', 'Name'), ('1', 'Begin Month'), ('1', 'Begin Day'), ('', 'Begin Year'), ('12', 'End Month'), ('31', 'End Day'), ('', 'End Year'), ('', 'Start Day of Week'), ('Yes', 'Weather File Holidays'), ('Yes', 'Weather File DST'), ('No', 'Weekend Holiday Rule'), ('Yes', 'Rain'), ('Yes', 'Snow')])
    I.hdr('MATERIALS')

    def mat(n, t, k, rho, cp, rough='MediumSmooth', note=''):
        I.obj('Material', [(n, 'Name'), (rough, 'Roughness'), (f'{t:.4f}', 'Thickness {m}' + note), (f'{k:.5f}', 'Conductivity {W/m-K}'), (rho, 'Density'), (cp, 'Specific Heat')])
    I.obj('Material:NoMass', [('Vinyl Siding', 'Name'), ('Smooth', 'Roughness'), (f'{0.62 * RSI:.4f}', 'Thermal Resistance (R-0.62)'), ('0.9', 'Thermal Absorptance'), (SV('siding_abs', 0.6), 'Solar Absorptance'), (SV('siding_abs', 0.6), 'Visible Absorptance')])
    mat('OSB 7/16', 0.0111, 0.12359, 650, 1880)
    mat('Gypsum 1/2', 0.0127, 0.16026, 800, 1090)
    Wd = WALLS[wall]
    layers = ['Vinyl Siding']
    if Wd.get('icf'):
        mat('ICF EPS', 0.0635, 0.033456, 24, 1210, 'VeryRough')
        mat('ICF Concrete', 0.1524, 1.95, 2240, 900, 'MediumRough')
        layers += ['ICF EPS', 'ICF Concrete', 'ICF EPS']
    else:
        layers.append('OSB 7/16')
        if Wd.get('foam'):
            mat(f'{wall} Exterior Foam', Wd['foam'], 0.02885, 29, 1210)
            layers.append(f'{wall} Exterior Foam')
        t, k, rho, cp = Wd['core']
        mat(f'{wall} Core', t, k, rho, cp, note='  (equivalent layer, workbook)')
        layers.append(f'{wall} Core')
    layers.append('Gypsum 1/2')
    mat(f'Attic Insulation R{attic}', attic * RSI * 0.045, 0.045, 12, 840, 'Rough')
    I.obj('Material:NoMass', [('Asphalt Shingles', 'Name'), ('VeryRough', 'Roughness'), ('0.0775', 'Thermal Resistance'), ('0.9', 'Thermal Absorptance'), (SV('roof_abs', 0.75), 'Solar Absorptance'), (SV('roof_abs', 0.75), 'Visible Absorptance')])
    I.obj('Material:AirGap', [('Partition Air Space', 'Name'), ('0.15', 'Thermal Resistance')])
    if stories > 1 or basement:
        mat('Subfloor 3/4', 0.0191, 0.12, 540, 1210)
    if kiva or fc_bsmt:
        mat('Concrete 8in Wall', 8 * IN, 1.95, 2240, 900, 'MediumRough')
    if kiva:
        mat('Concrete 4in Slab', 4 * IN, 1.95, 2240, 900, 'MediumRough')
    if (kiva or fc_bsmt) and fnd_R:
        mat(f'Foundation XPS R{fnd_R:g}', fnd_R * RSI * 0.02885, 0.02885, 29, 1210, note=f'  (R-{fnd_R:g})')
    I.hdr(f'WINDOW - {window} - {win_method}')
    U, SHGC, panes, coat = WINDOWS[window]
    I.obj('WindowMaterial:SimpleGlazingSystem', [('Glazing', 'Name'), (f'{U * 5.678:.3f}', f'U-Factor (U-{U:.3f} IP)'), (f'{SHGC:.2f}', 'SHGC'), ('0.50', 'Visible Transmittance (placeholder)')])
    I.obj('Construction', [('Window', 'Name'), ('Glazing', 'Outside Layer')])
    I.hdr('CONSTRUCTIONS (outside to inside)')
    I.obj('Construction', [(f'Wall {wall}', 'Name')] + [(x, 'Outside Layer' if i == 0 else f'Layer {i + 1}') for i, x in enumerate(layers)])
    I.obj('Construction', [('Ceiling', 'Name'), (f'Attic Insulation R{attic}', 'Outside Layer (attic side)'), ('Gypsum 1/2', 'Layer 2')])
    I.obj('Construction', [('Ceiling Reversed', 'Name'), ('Gypsum 1/2', 'Outside Layer'), (f'Attic Insulation R{attic}', 'Layer 2')])
    I.obj('Construction', [('Roof', 'Name'), ('Asphalt Shingles', 'Outside Layer'), ('OSB 7/16', 'Layer 2')])
    I.obj('Construction', [('Gable Wall', 'Name'), ('Vinyl Siding', 'Outside Layer'), ('OSB 7/16', 'Layer 2')])
    I.obj('Construction', [('Interior Partition', 'Name'), ('Gypsum 1/2', 'Outside Layer'), ('Partition Air Space', 'Layer 2'), ('Gypsum 1/2', 'Layer 3')])
    if stories > 1 or basement:
        I.obj('Construction', [('Interior Floor', 'Name'), ('Subfloor 3/4', 'Outside Layer')])
    if kiva:
        I.obj('Construction', [('Slab Floor', 'Name'), ('Concrete 4in Slab', 'Outside Layer')])
        I.obj('Construction', [('Foundation Wall', 'Name'), ('Concrete 8in Wall', 'Outside Layer')])
    if fc_bsmt:
        I.obj('Construction', [('Basement Wall Above Grade', 'Name'), ('Concrete 8in Wall', 'Outside Layer')] + ([(f'Foundation XPS R{fnd_R:g}', 'Layer 2 (interior continuous insulation)')] if fnd_R else []))
    I.hdr(f'FOUNDATION - {fnd_method}')
    ground_floor = 'Basement Floor' if basement else f'{zones[0]} Floor'
    if fc_bsmt:
        below = HB - bsmt_above_ft * FT
        I.note(f'Conditioned basement, F/C-factor method: walls {bsmt_above_ft:g} ft above grade (concrete + R-{fnd_R:g} interior), {below / FT:.0f} ft below grade as a C-factor wall.')
        I.note(f'C-factor {c_factor:.3f} Btu/h-ft2-F = 1/(0.877 + R-{fnd_R:g}) (ASHRAE 90.1 Table A4.2: C-1.140 R-0, C-0.119 R-7.5, C-0.092 R-10). Excludes soil and air films.')
        I.note(f'Basement floor F-factor {f_factor} Btu/h-ft-F (uninsulated slab value; conservative for a floor {below / FT:.0f} ft below grade). Ground temps from the weather file.')
        I.obj('Construction:CfactorUndergroundWall', [('Basement C-Factor Wall', 'Name'), (f'{c_factor * 5.678:.4f}', f'C-Factor {{W/m2-K}} (C-{c_factor:.3f} IP)'), (f'{below:.4f}', 'Height {m} (depth below grade)')])
        I.obj('Construction:FfactorGroundFloor', [('Slab FFactor', 'Name'), (f'{f_factor * 1.7307:.3f}', 'F-Factor {W/m-K}'), (f'{AREA:.2f}', 'Area {m2}'), (f'{PERIM:.3f}', 'PerimeterExposed {m}')])
    elif fnd_method == 'Slab - F-factor':
        I.note(f'F-factor {f_factor} Btu/h-ft-F (0.73 uninsulated, 0.54 R-10 x 2 ft; ASHRAE 90.1 Table A6.3). Ground temps from the weather file.')
        I.obj('Construction:FfactorGroundFloor', [('Slab FFactor', 'Name'), (f'{f_factor * 1.7307:.3f}', 'F-Factor {W/m-K}'), (f'{AREA:.2f}', 'Area {m2}'), (f'{PERIM:.3f}', 'PerimeterExposed {m}')])
    elif kiva:
        ins = f'Foundation XPS R{fnd_R:g}' if fnd_R else ''
        if basement:
            I.note(f'Conditioned basement: 8 ft concrete wall, {bsmt_above_ft:g} ft above grade, interior continuous R-{fnd_R:g} full height, uninsulated floor')
            vals = ['', '', '', ins, f'{HB:.4f}' if ins else '', '', '', '', '', '', f'{bsmt_above_ft * FT:.4f}', '0.2', '']
        else:
            I.note(f'Slab on grade: exterior slab-edge R-{fnd_R:g}, {edge_ft:g} ft deep; 8 in stem wall, slab 8 in above grade')
            vals = ['', '', '', '', '', '', '', '', ins, f'{edge_ft * FT:.4f}' if ins else '', '0.2032', '0.3', 'Foundation Wall']
        I.obj('Foundation:Kiva', [('Kiva Foundation', 'Name'), ('', 'Initial Indoor Air Temperature')] + list(zip(vals, ['Interior Horizontal Insulation Material', 'Interior Horizontal Insulation Depth', 'Interior Horizontal Insulation Width', 'Interior Vertical Insulation Material', 'Interior Vertical Insulation Depth {m}', 'Exterior Horizontal Insulation Material', 'Exterior Horizontal Insulation Depth', 'Exterior Horizontal Insulation Width', 'Exterior Vertical Insulation Material', 'Exterior Vertical Insulation Depth {m}', 'Wall Height Above Grade {m}', 'Wall Depth Below Slab {m}', 'Footing Wall Construction'])))
        I.obj('Foundation:Kiva:Settings', [(SV('soil_k', 1.73), 'Soil Conductivity'), ('1842', 'Soil Density'), ('419', 'Soil Specific Heat'), ('0.9', 'Ground Solar Absorptivity'), ('0.9', 'Ground Thermal Absorptivity'), ('0.03', 'Ground Surface Roughness'), ('40', 'Far-Field Width'), ('ZeroFlux', 'Deep-Ground Boundary Condition'), ('40', 'Deep-Ground Depth {m}'), ('0.02', 'Minimum Cell Dimension'), ('1.5', 'Maximum Cell Growth Coefficient'), ('Hourly', 'Simulation Timestep')])
        I.obj('SurfaceProperty:ExposedFoundationPerimeter', [(ground_floor, 'Surface Name'), ('TotalExposedPerimeter', 'Method'), (f'{PERIM:.6f}', 'Total Exposed Perimeter {m}')])
    I.hdr('ZONES')

    def zone(n, part):
        zoff = f'{bsmt_above_ft * FT:.4f}' if fc_bsmt else '0'
        I.obj('Zone', [(n, 'Name'), ('0', 'Rel North'), ('0', 'X'), ('0', 'Y'), (zoff, 'Z Origin {m}'), ('1', 'Type'), ('1', 'Multiplier'), ('autocalculate', 'Ceiling Height'), ('autocalculate', 'Volume'), ('autocalculate', 'Floor Area'), ('', 'Inside Convection'), ('', 'Outside Convection'), (part, 'Part of Total Floor Area')])
    for z in zones:
        zone(z, 'Yes')
    zone('Attic', 'No')
    if basement:
        zone('Basement', 'No')
    I.hdr('GEOMETRY')

    def surf(name, typ, con, zn, bc, bco, verts):
        out = bc == 'Outdoors'
        f = [(name, 'Name'), (typ, 'Surface Type'), (con, 'Construction'), (zn, 'Zone'), ('', 'Space'), (bc, 'Outside Boundary Condition'), (bco, 'Outside Boundary Condition Object'), ('SunExposed' if out else 'NoSun', 'Sun'), ('WindExposed' if out else 'NoWind', 'Wind'), ('autocalculate', 'View Factor to Ground'), (str(len(verts)), 'Number of Vertices')]
        f += [(vtx(v), f'Vertex {i + 1}') for i, v in enumerate(verts)]
        I.obj('BuildingSurface:Detailed', f)

    def box(z0, z1):
        return {'South': [(0, 0, z1), (0, 0, z0), (L, 0, z0), (L, 0, z1)], 'East': [(L, 0, z1), (L, 0, z0), (L, W, z0), (L, W, z1)], 'North': [(L, W, z1), (L, W, z0), (0, W, z0), (0, W, z1)], 'West': [(0, W, z1), (0, W, z0), (0, 0, z0), (0, 0, z1)]}
    dn = lambda z: [(0, 0, z), (0, W, z), (L, W, z), (L, 0, z)]
    up = lambda z: [(0, 0, z), (L, 0, z), (L, W, z), (0, W, z)]
    win_walls = []
    for s, z in enumerate(zones):
        z0, z1 = (s * H, (s + 1) * H)
        for side, v in box(z0, z1).items():
            surf(f'{z} Wall {side}', 'Wall', f'Wall {wall}', z, 'Outdoors', '', v)
            win_walls.append((f'{z} Wall {side}', v))
        if s == 0:
            if basement:
                surf(f'{z} Floor', 'Floor', 'Interior Floor', z, 'Surface', 'Basement Ceiling', dn(0))
            elif fnd_method == 'Slab - F-factor':
                surf(f'{z} Floor', 'Floor', 'Slab FFactor', z, 'GroundFCfactorMethod', '', dn(0))
            else:
                surf(f'{z} Floor', 'Floor', 'Slab Floor', z, 'Foundation', 'Kiva Foundation', dn(0))
        else:
            surf(f'{z} Floor', 'Floor', 'Interior Floor', z, 'Surface', f'{zones[s - 1]} Ceiling', dn(z0))
        if s == stories - 1:
            surf(f'{z} Ceiling', 'Ceiling', 'Ceiling', z, 'Surface', 'Attic Floor', up(z1))
        else:
            surf(f'{z} Ceiling', 'Ceiling', 'Interior Floor', z, 'Surface', f'{zones[s + 1]} Floor', up(z1))
    if basement:
        surf('Basement Ceiling', 'Ceiling', 'Interior Floor', 'Basement', 'Surface', f'{zones[0]} Floor', up(0))
        if fc_bsmt:
            zg = -bsmt_above_ft * FT
            for side, v in box(zg, 0).items():
                surf(f'Basement Wall {side} Above Grade', 'Wall', 'Basement Wall Above Grade', 'Basement', 'Outdoors', '', v)
            for side, v in box(-HB, zg).items():
                surf(f'Basement Wall {side}', 'Wall', 'Basement C-Factor Wall', 'Basement', 'GroundFCfactorMethod', '', v)
            surf('Basement Floor', 'Floor', 'Slab FFactor', 'Basement', 'GroundFCfactorMethod', '', dn(-HB))
        else:
            for side, v in box(-HB, 0).items():
                surf(f'Basement Wall {side}', 'Wall', 'Foundation Wall', 'Basement', 'Foundation', 'Kiva Foundation', v)
            surf('Basement Floor', 'Floor', 'Slab Floor', 'Basement', 'Foundation', 'Kiva Foundation', dn(-HB))
    surf('Attic Floor', 'Floor', 'Ceiling Reversed', 'Attic', 'Surface', f'{zones[-1]} Ceiling', [(0, W, ztop), (L, W, ztop), (L, 0, ztop), (0, 0, ztop)])
    surf('Roof South', 'Roof', 'Roof', 'Attic', 'Outdoors', '', [(0, W / 2, HT), (0, 0, ztop), (L, 0, ztop), (L, W / 2, HT)])
    surf('Roof North', 'Roof', 'Roof', 'Attic', 'Outdoors', '', [(L, W / 2, HT), (L, W, ztop), (0, W, ztop), (0, W / 2, HT)])
    surf('Gable East', 'Wall', 'Gable Wall', 'Attic', 'Outdoors', '', [(L, W / 2, HT), (L, 0, ztop), (L, W, ztop)])
    surf('Gable West', 'Wall', 'Gable Wall', 'Attic', 'Outdoors', '', [(0, W / 2, HT), (0, W, ztop), (0, 0, ztop)])
    I.hdr(f'WINDOWS - {wwr}% of each wall, one centered window per wall')
    for wn, (UL, LL, LR, UR) in win_walls:
        wl = math.dist(LL[:2], LR[:2])
        a = wwr_f * wl * H
        h = 5 * FT
        w = a / h
        if w > 0.95 * wl:
            w = 0.95 * wl
            h = a / w
        sill = min(2.5 * FT, H - h - 0.5 * FT)
        u0 = (1 - w / wl) / 2
        u1 = 1 - u0
        vb = sill / H
        vt = (sill + h) / H
        P = lambda u, t: tuple((LL[i] + u * (LR[i] - LL[i]) + t * (UL[i] - LL[i]) for i in range(3)))
        f = [(wn.replace('Wall', 'Window'), 'Name'), ('Window', 'Surface Type'), ('Window', 'Construction'), (wn, 'Building Surface'), ('', 'Outside BC Object'), ('autocalculate', 'View Factor to Ground'), ('', 'Frame and Divider'), ('1', 'Multiplier'), ('4', 'Vertices')]
        f += [(vtx(p), f'Vertex {i + 1}') for i, p in enumerate([P(u0, vt), P(u0, vb), P(u1, vb), P(u1, vt)])]
        I.obj('FenestrationSurface:Detailed', f)
    for z in zones:
        I.obj('InternalMass', [(f'{z} Partitions', 'Name'), ('Interior Partition', 'Construction'), (z, 'Zone'), ('', 'Space'), (f'{AREA:.2f}', 'Surface Area')])
    I.hdr('SCHEDULES')
    for n, lo, hi, t in [('Fraction', 0, 1, 'Continuous'), ('Temperature', -60, 200, 'Continuous'), ('Control Type', 0, 4, 'Discrete')]:
        I.obj('ScheduleTypeLimits', [(n, 'Name'), (lo, 'Lower'), (hi, 'Upper'), (t, 'Numeric Type')])
    I.obj('ScheduleTypeLimits', [('Any Number', 'Name')])

    def cmp(n, lim, rows):
        f = [(n, 'Name'), (lim, 'Type Limits'), ('Through: 12/31', ''), ('For: AllDays', '')]
        for t, v in rows:
            f += [(f'Until: {t}', ''), (v, '')]
        I.obj('Schedule:Compact', f)
    occ = [('07:00', 1.0), ('09:00', 0.5), ('17:00', 0.25), ('22:00', 0.85), ('24:00', 1.0)]
    eq = [('06:00', 0.3), ('09:00', 0.7), ('17:00', 0.5), ('22:00', 1.0), ('24:00', 0.5)]
    cmp('Always On', 'Fraction', [('24:00', 1)])
    cmp('Heating Setpoint', 'Temperature', [('24:00', round((SV('heat_F', 72) - 32) / 1.8, 2))])
    cmp('Cooling Setpoint', 'Temperature', [('24:00', round((SV('cool_F', 75) - 32) / 1.8, 2))])
    cmp('Control Type', 'Control Type', [('24:00', 4)])
    cmp('Activity', 'Any Number', [('24:00', 120)])
    cmp('Occupancy', 'Fraction', occ)
    cmp('Lights and Plug Loads', 'Fraction', eq)

    def hs(rows):
        s = p = 0
        for t, v in rows:
            h = int(t[:2])
            s += (h - p) * v
            p = h
        return s
    ig = (17900 + 23.8 * area_ft2 + 4104 * beds) / 3.412 * SV('gains_mult', 1.0)
    occs = beds + 1
    occ_people = occs * SV('gains_mult', 1.0)
    eqW = (ig - occ_people * 120 * hs(occ)) / hs(eq)
    I.hdr(f'INTERNAL GAINS - 2024 IECC: {ig * 3.412:,.0f} Btu/day, split evenly by story')
    for z in zones:
        I.obj('People', [(f'{z} Occupants', 'Name'), (z, 'Zone'), ('Occupancy', 'Schedule'), ('People', 'Method'), (f'{occ_people / stories:.2f}', 'Number of People'), ('', ''), ('', ''), ('0.3', 'Fraction Radiant'), ('autocalculate', 'Sensible Fraction'), ('Activity', 'Activity Schedule')])
        I.obj('ElectricEquipment', [(f'{z} Lights and Plug Loads', 'Name'), (z, 'Zone'), ('Lights and Plug Loads', 'Schedule'), ('EquipmentLevel', 'Method'), (f'{eqW / stories:.1f}', 'Design Level {W}'), ('', ''), ('', ''), ('0.05', 'Fraction Latent'), ('0.3', 'Fraction Radiant'), ('0', 'Fraction Lost')])
    ach50 = float(SV('ach50', C['ach50'])) * SV('ach50_mult', 1.0)
    cfm50 = ach50 * vol_cond / 0.0283168 / 60
    ela = 0.055 * cfm50 * 6.4516
    stack, wind = (0.000145, 0.000174) if stories == 1 else (0.00029, 0.000231)
    vent = (0.03 * area_ft2 + 7.5 * occs) * SV('vent_mult', 1.0)
    if not SV('mech_vent', True):
        vent = 0
    hrv = float(SV('hrv_eff', C.get('hrv', 0.0))) if vent > 0 else 0.0
    I.hdr(f'AIR - {ach50:g} ACH50 on total conditioned volume ({cfm50:,.0f} CFM50); ' + (f'ventilation {vent:.0f} cfm (ASHRAE 62.2)' if vent > 0 else 'no mechanical ventilation') + (f", heat recovery {hrv:.0%} sensible (2024 IECC R403.6.1), modeled as {1 - hrv:.0%} of the airflow's heat load" if hrv > 0 else ''))
    for z in zones:
        I.obj('ZoneInfiltration:EffectiveLeakageArea', [(f'{z} Infiltration', 'Name'), (z, 'Zone'), ('Always On', 'Schedule'), (f'{ela / stories:.1f}', 'ELA {cm2}'), (stack, 'Stack Coefficient'), (wind, 'Wind Coefficient (shelter class 3)')])
        if vent > 0:
            I.obj('ZoneVentilation:DesignFlowRate', [(f'{z} Ventilation', 'Name'), (z, 'Zone'), ('Always On', 'Schedule'), ('Flow/Zone', 'Method'), (f'{vent * (1 - hrv) / stories * 0.000471947:.4f}', 'Design Flow {m3/s}' + (f' (thermal: {1 - hrv:.0%} of {vent:.0f} cfm; {hrv:.0%} heat recovered)' if hrv > 0 else '')), ('', ''), ('', ''), ('', ''), ('Balanced', 'Type'), ('0', 'Fan Pressure'), ('1', 'Fan Efficiency'), ('1', 'A'), ('0', 'B'), ('0', 'C'), ('0', 'D')])
    I.obj('ZoneInfiltration:DesignFlowRate', [('Attic Ventilation', 'Name'), ('Attic', 'Zone'), ('Always On', 'Schedule'), ('AirChanges/Hour', 'Method'), ('', ''), ('', ''), ('', ''), (SV('attic_ach', 1.5), 'ACH'), ('1', 'A'), ('0', 'B'), ('0', 'C'), ('0', 'D')])
    I.hdr('THERMOSTATS AND IDEAL LOADS (72 F heat / 75 F cool)')
    I.obj('ThermostatSetpoint:DualSetpoint', [('Dual Setpoint', 'Name'), ('Heating Setpoint', 'Heating'), ('Cooling Setpoint', 'Cooling')])
    for z in cond:
        I.obj('ZoneControl:Thermostat', [(f'{z} Thermostat', 'Name'), (z, 'Zone'), ('Control Type', 'Control Type Schedule'), ('ThermostatSetpoint:DualSetpoint', 'Control Type'), ('Dual Setpoint', 'Control Name')])
        I.obj('ZoneHVAC:EquipmentConnections', [(z, 'Zone'), (f'{z} Equipment', 'Equipment List'), (f'{z} Supply Inlet', 'Inlet Node'), ('', 'Exhaust Node'), (f'{z} Air Node', 'Zone Air Node'), (f'{z} Return', 'Return Node')])
        I.obj('ZoneHVAC:EquipmentList', [(f'{z} Equipment', 'Name'), ('SequentialLoad', 'Scheme'), ('ZoneHVAC:IdealLoadsAirSystem', 'Type'), (f'{z} Ideal Loads', 'Name'), ('1', 'Cooling Sequence'), ('1', 'Heating Sequence'), ('', ''), ('', '')])
        I.obj('ZoneHVAC:IdealLoadsAirSystem', [(f'{z} Ideal Loads', 'Name'), ('', 'Availability'), (f'{z} Supply Inlet', 'Supply Node'), ('', ''), ('', '')])
    I.hdr('OUTPUTS')
    I.obj('OutputControl:Table:Style', [('CommaAndHTML', 'Separator')])
    I.obj('Output:Table:SummaryReports', [('AllSummary', 'Report')])
    for v in ['Zone Ideal Loads Supply Air Total Heating Energy', 'Zone Ideal Loads Supply Air Total Cooling Energy']:
        for fr in ['Monthly', 'RunPeriod']:
            I.obj('Output:Variable', [('*', 'Key'), (v, 'Variable'), (fr, 'Frequency')])
    wtag = window.split(' (')[0].replace('Marvin ', 'MV-').replace('1980s double clear, metal frame', '1980s-metal').replace('1980s double clear, non-metal frame', '1980s-nonmetal').replace(' + dividers', 'Div').replace(',', '').replace(' ', '')
    tag = f"{city.replace(' ', '')}_{house}_{wall}_{wtag}_{('SG' if win_method == 'Simple glazing' else 'LBL')}_{fnd_method.replace(' - ', '-').replace(' ', '').replace('/', '')}_WWR{wwr}_O{orient}_R{attic}"
    if ach50 != C['ach50']:
        tag += f'_A{ach50:g}'
    if vent <= 0:
        tag += '_NoVent'
    if hrv != (C.get('hrv', 0.0) if vent > 0 else 0.0):
        tag += f'_HRV{round(hrv * 100)}'
    tag = re.sub('[^A-Za-z0-9_-]', '', tag)
    return (I.text(), tag, C['epw'])

from thermal_home_modeling.energyplus.result_parser import SQLiteResultParser

VARIABLES = {'supply_air_heating_j': 'Zone Ideal Loads Supply Air Total Heating Energy', 'supply_air_cooling_j': 'Zone Ideal Loads Supply Air Total Cooling Energy', 'zone_heating_j': 'Zone Ideal Loads Zone Total Heating Energy', 'zone_cooling_j': 'Zone Ideal Loads Zone Total Cooling Energy'}

def objects(text):
    stripped = re.sub('!.*', '', text)
    return [[v.strip() for v in obj.split(',')] for obj in stripped.split(';') if obj.strip()]

def conditioned_keys(text):
    return [o[1] for o in objects(text) if o[0].lower() == 'zonehvac:idealloadsairsystem']

def add_outputs(text):
    existing = objects(text)
    if not any((o[0].lower() == 'output:sqlite' for o in existing)):
        text += '\nOutput:SQLite,SimpleAndTabular;\n'
    for variable in VARIABLES.values():
        if not any((o[0].lower() == 'output:variable' and o[1] == '*' and (o[2] == variable) and (o[3].lower().replace(' ', '') == 'runperiod') for o in existing)):
            text += f'Output:Variable,*,{variable},RunPeriod;\n'
    return text

def parse(directory, keys):
    if not keys or len(set((k.casefold() for k in keys))) != len(keys):
        raise ValueError('Expected unique conditioned ideal-loads systems')
    totals = {field: 0.0 for field in VARIABLES}
    contributions = {}
    parser = SQLiteResultParser(None)
    for key in keys:
        values = parser.parse_raw_annual_variables(Path(directory), VARIABLES, key=key)
        contributions[key] = values
        for field, value in values.items():
            totals[field] += value['value']
    return dict(totals, **{k.removesuffix('_j') + '_kwh': v / 3600000 for k, v in totals.items()}, contributions=contributions)
