"""Offline structural comparison of saved reference models."""
from thermal_home_modeling.energyplus.residential_native import objects
def geometry_summary(text):
    import math
    areas = {}
    zones = []
    for obj in objects(text):
        if obj[0].lower() == 'zone':
            zones.append(obj[1])
        if obj[0].lower() != 'buildingsurface:detailed':
            continue
        vertices = [tuple((float(v) for v in obj[i:i + 3])) for i in range(12, len(obj), 3)]
        cross = [0.0, 0.0, 0.0]
        for a, b in zip(vertices, vertices[1:] + vertices[:1]):
            cross[0] += a[1] * b[2] - a[2] * b[1]
            cross[1] += a[2] * b[0] - a[0] * b[2]
            cross[2] += a[0] * b[1] - a[1] * b[0]
        key = obj[4] + ' / ' + obj[2]
        areas[key] = areas.get(key, 0) + math.sqrt(sum((v * v for v in cross))) / 2
    return dict(zones=zones, surface_area_m2_by_zone_and_type=areas)

def physical_objects(text):
    result = []
    for obj in objects(text):
        if obj[0].lower().startswith('output') or obj[0].lower() == 'version':
            continue
        while obj[-1] == '':
            obj.pop()
        result.append(obj)
    return result
