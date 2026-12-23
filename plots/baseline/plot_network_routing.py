from pathlib import Path
from collections import Counter
import json
import re
import hashlib
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.lines import Line2D
from matplotlib.patches import FancyArrowPatch

BASE = Path(__file__).resolve().parent
PERIOD = 3
SCENARIO = 'SAA_122'

def find_json(stem):
    exact = BASE / f'{stem}.json'
    if exact.is_file():
        return exact
    matches = sorted(BASE.glob(f'{stem}*.json'))
    if len(matches) != 1:
        raise FileNotFoundError(f'Expected exactly one {stem}*.json in {BASE}; found {len(matches)}')
    return matches[0]

RESULT = find_json('result')
INPUT = find_json('input_instance')
OUT = RESULT.parent
result = json.loads(RESULT.read_text(encoding='utf-8'))
instance = json.loads(INPUT.read_text(encoding='utf-8'))
assert result['audit']['valid'], 'Solution audit failed'
key = f'{PERIOD}|{SCENARIO}'
if key not in result['routes']:
    raise KeyError(f'Route block not found: {key}')
block = result['routes'][key]
design = result['facility_design'][str(PERIOD)]
coords = {f['facility_id']: (f['x'], f['y']) for f in instance['facilities']}
coords.update({c['customer_id']: (c['x'], c['y']) for c in instance['customers']})

font = 'Times New Roman' if any(f.name == 'Times New Roman' for f in font_manager.fontManager.ttflist) else 'DejaVu Serif'
plt.rcParams.update({'font.family': font, 'font.size': 11, 'pdf.fonttype': 42, 'figure.facecolor': 'white'})
fig, ax = plt.subplots(figsize=(10, 7))
ax.set_aspect('equal', adjustable='box')
ax.set_xlabel('X coordinate')
ax.set_ylabel('Y coordinate')
xs, ys = zip(*coords.values())
ax.set_xlim(min(xs)-6, max(xs)+6)
ax.set_ylim(min(ys)-6, max(ys)+6)

def node_style(node):
    if node.startswith('WP'):
        return 's', 280, 8
    elif node.startswith('DP'):
        return '^', 220, 6
    else:
        return 'o', 140, 6
    
def draw_route(path, color, linestyle):
    arcs = list(zip(path[:-1], path[1:]))
    for origin, destination in arcs:
        if origin == destination:
            continue
        curvature = (
            0.18
            if (destination, origin) in arcs
            else 0.0
        )
        arrow = FancyArrowPatch(
            posA=coords[origin],
            posB=coords[destination],
            arrowstyle='-|>',
            mutation_scale=11,
            connectionstyle=f'arc3,rad={curvature}',
            shrinkA=node_style(origin)[2],
            shrinkB=node_style(destination)[2],
            color=color,
            linestyle=linestyle,
            linewidth=1.35,
            zorder=2
        )
        ax.add_patch(arrow)

route_handles = []
patterns = Counter(tuple(r['path']) for r in block['E1'])
for path, count in patterns.items():
    draw_route(path, '#333333', '--')
    label = 'E1: ' + '–'.join(path[:-1])
    route_handles.append(Line2D([0],[0],color='#333333',ls='--',label=label))

palette = plt.get_cmap('tab10')
for i, route in enumerate(block['E2'], 1):
    color = palette((i-1) % 10)
    draw_route(route['path'], color, '-')
    route_handles.append(Line2D([0],[0],color=color,lw=1.5,label=f'E2 trip {i}'))

for node, (x,y) in coords.items():
    marker, size, _ = node_style(node)
    active = bool(design.get(node, 0))
    ax.scatter(x,y,marker=marker,s=size,facecolor='#244B83' if active else 'white',edgecolor='#333333',linewidth=1,zorder=5)
    number = re.search(r'\d+$',node).group()
    ax.annotate(number,(x,y),xytext=(0,-2.5 if marker=='^' else 0),textcoords='offset points',ha='center',va='center',fontsize=9,color='white' if active else '#222222',zorder=6)

node_handles = [Line2D([0],[0],marker=m,ls='none',markerfacecolor='white',markeredgecolor='#333333',markersize=10,label=label) for m,label in [('s','WP'),('^','DP'),('o','Customer')]]
node_handles.append(Line2D([0],[0],marker='s',ls='none',markerfacecolor='#244B83',markeredgecolor='#333333',markersize=10,label='Operating facility'))
ax.legend(handles=node_handles+route_handles,loc='upper left',bbox_to_anchor=(1.02,1),frameon=False,fontsize=10)
fig.tight_layout()
name = f'Figure_Network_Routing_t{PERIOD}_{SCENARIO}'
for ext in ('png','pdf'):
    fig.savefig(OUT/f'{name}.{ext}',dpi=600,bbox_inches='tight',facecolor='white')
plt.close(fig)
print(f'Figures saved to {OUT}; font: {font}')
print(f'Route block: {key}; E1 trips: {len(block["E1"])}; E2 routes: {len(block["E2"])}')
