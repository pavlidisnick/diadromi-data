"""Builds stations.csv and stations-ODbL.txt from OpenStreetMap, for the Diadromi app.

python build.py [--cache DIR] [--retry-wait SECONDS]
With --cache, fuel.json and places.json in DIR are used if present, and saved there when downloaded.
Each Overpass query is tried 6 times, waiting 10, 20, 40, 60, 60 minutes in between (Overpass often answers 504 or
is unreachable for a while); an empty or errored answer counts as a failed try. The files are written only at the end,
so a failed run leaves the last good list in place.
"""
import argparse
import csv
import datetime
import io
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict

from nomoi import unit_to_nomos

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, 'stations.csv')
LICENCE = os.path.join(ROOT, 'stations-ODbL.txt')
LICENCE_TEXT = '''stations.csv: fuel stations and place names from OpenStreetMap
© OpenStreetMap contributors. Downloaded {date} through the Overpass API.
This database is made available under the Open Database License (ODbL) 1.0:
https://opendatacommons.org/licenses/odbl/1-0/
Built by build.py in https://github.com/pavlidisnick/diadromi-data
'''
TRIES = 6
MAX_WAIT = 3600
SERVER = 'https://overpass-api.de/api/interpreter'
AREA = '(area["ISO3166-1"="GR"][admin_level=2];area["ISO3166-1"="CY"][admin_level=2];)->.a;'
QUERIES = {
    'fuel.json': '[out:json][timeout:180];' + AREA + 'nwr["amenity"="fuel"](area.a);out center tags;',
    'places.json': '[out:json][timeout:240];' + AREA +
                   'node["place"~"^(city|town|village|suburb|neighbourhood|quarter)$"](area.a);out tags center;',
    # Each Greek regional unit's tags, then the ids of the stations inside it: the fuel bulletin's prefecture.
    'units.json': '[out:json][timeout:300];area["ISO3166-1"="GR"][admin_level=2]->.gr;'
                  'rel(area.gr)["boundary"="administrative"]["admin_level"="6"];map_to_area->.units;'
                  'foreach.units->.u(.u out tags;nwr["amenity"="fuel"](area.u);out ids;);',
}
AREA_MAX_M = 5000
SUBURB_MAX_M = 5000
TOWN_MAX_M = 15000
GRID = 20  # cells per degree (0.05°)


def fetch(name, cache, retry_wait):
    path = os.path.join(cache, name) if cache else None
    if path and os.path.isfile(path):
        return json.load(open(path, encoding='utf-8'))
    for attempt in range(1, TRIES + 1):
        req = urllib.request.Request(
            SERVER,
            data=urllib.parse.urlencode({'data': QUERIES[name]}).encode(),
            headers={'User-Agent': 'Diadromi-data/1.0 (https://github.com/pavlidisnick/diadromi-data)',
                     'Accept': 'application/json'},
        )
        try:
            raw = urllib.request.urlopen(req, timeout=300).read()
            answer = json.loads(raw)
            # Overpass can answer 200 with nothing in it, or with part of the data and a 'remark' saying why.
            if not answer.get('elements') or 'remark' in answer:
                raise ValueError(answer.get('remark', 'empty answer'))
            break
        except Exception as e:  # 504s, timeouts, a cut-off answer
            print('%s: try %d failed: %s' % (name, attempt, e), flush=True)
            if attempt == TRIES:
                raise
            time.sleep(min(retry_wait * 2 ** (attempt - 1), MAX_WAIT))
    if path:
        os.makedirs(cache, exist_ok=True)
    if path:
        open(path, 'wb').write(raw)
    return json.loads(raw)


def point(e):
    return (e['lat'], e['lon']) if 'lat' in e else (e['center']['lat'], e['center']['lon'])


def metres(a, b):
    x = (b[1] - a[1]) * math.cos(math.radians(a[0]))
    y = b[0] - a[0]
    return math.hypot(x, y) * 111_320


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cache')
    ap.add_argument('--retry-wait', type=int, default=600)
    args = ap.parse_args()
    fuel = fetch('fuel.json', args.cache, args.retry_wait)['elements']
    places = [p for p in fetch('places.json', args.cache, args.retry_wait)['elements'] if p.get('tags', {}).get('name')]
    # Station (type, id) → the bulletin's prefecture; Cyprus has none.
    nomos_of = {}
    current = None
    for e in fetch('units.json', args.cache, args.retry_wait)['elements']:
        if e['type'] == 'area':
            name = e.get('tags', {}).get('name:el') or e.get('tags', {}).get('name', '')
            current = unit_to_nomos(name)
            if current is None:
                print('unknown regional unit: %s' % name)
        elif current:
            nomos_of[(e['type'], e['id'])] = current
    grid = defaultdict(list)
    for p in places:
        grid[(int(p['lat'] * GRID), int(p['lon'] * GRID))].append(p)

    def nearest(q, max_m, kinds=None):
        best = None
        k = (int(q[0] * GRID), int(q[1] * GRID))
        reach = max(2, math.ceil(max_m / 111_320 * GRID) + 1)
        for i in range(-reach, reach + 1):
            for j in range(-reach, reach + 1):
                for p in grid[(k[0] + i, k[1] + j)]:
                    if kinds and p['tags'].get('place') not in kinds:
                        continue
                    d = metres(q, (p['lat'], p['lon']))
                    if d <= max_m and (best is None or d < best[0]):
                        best = (d, p['tags']['name'])
        return best[1].strip() if best else ''

    rows = []
    for e in fuel:
        t = e.get('tags', {})
        lat, lon = point(e)
        brand = (t.get('brand') or t.get('name') or '').strip()
        area = nearest((lat, lon), AREA_MAX_M)
        # Wider names only for search (spec §10): the nearest suburb and the nearest town or city,
        # e.g. «Ανάληψη» and «Θεσσαλονίκη» around «Φάληρο».
        wider = [nearest((lat, lon), SUBURB_MAX_M, ('suburb',)), nearest((lat, lon), TOWN_MAX_M, ('town', 'city'))]
        district = ', '.join(dict.fromkeys(w for w in wider if w and w != area))
        rows.append([brand, area, t.get('addr:street', '').strip(), district, '%.5f' % lat, '%.5f' % lon, nomos_of.get((e['type'], e['id']), '')])
    rows.sort(key=lambda r: (float(r[4]), float(r[5])))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator='\n')
    w.writerow(['brand', 'area', 'street', 'district', 'lat', 'lon', 'nomos'])
    w.writerows(rows)
    open(OUT, 'w', encoding='utf-8', newline='').write(buf.getvalue())
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    open(LICENCE, 'w', encoding='utf-8', newline='\n').write(LICENCE_TEXT.format(date=today))
    print('%d stations, %d with a brand, %d with an area, %d with a district, %d with a prefecture, %d bytes' %
          (len(rows), sum(1 for r in rows if r[0]), sum(1 for r in rows if r[1]), sum(1 for r in rows if r[3]),
           sum(1 for r in rows if r[6]), len(buf.getvalue().encode())))


if __name__ == '__main__':
    sys.exit(main())
