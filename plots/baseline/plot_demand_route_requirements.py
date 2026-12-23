from pathlib import Path
import json
import argparse
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator
from matplotlib.font_manager import fontManager

BASE = Path(__file__).resolve().parent
E1, E2, DEMAND, THRESHOLD = '#244A78', '#F2BC72', '#963B28', '#777777'

def resolve(name, explicit):
    if explicit:
        return Path(explicit)
    exact = BASE / (name + '.json')
    if exact.exists():
        return exact
    matches = sorted(BASE.glob(name + '*.json'))
    if len(matches) != 1:
        raise ValueError(f'Expected one {name} JSON; found {matches}. Specify --input or --result.')
    return matches[0]

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path)
    parser.add_argument('--result', type=Path)
    parser.add_argument('--output', type=Path, default=BASE / 'figures_demand_routes_fixed')
    args = parser.parse_args()
    ip, rp = resolve('input_instance', args.input), resolve('result', args.result)
    instance = json.loads(ip.read_text(encoding='utf-8-sig'))
    result = json.loads(rp.read_text(encoding='utf-8-sig'))
    print('Input:', ip, '\nResult:', rp)
    scenarios = sorted(s['scenario_id'] for s in instance['scenarios'])
    demand = {(int(p['period']), s['scenario_id']): sum(p['demand'].values())
              for s in instance['scenarios'] for p in s['periods']}
    periods = sorted({p for p, s in demand})
    if len(periods) != 5:
        raise ValueError('This 3+2 layout requires five planning periods.')
    data = {}
    for p in periods:
        rows = [(demand[p,s], len(result['routes'][f'{p}|{s}']['E1']),
                 len(result['routes'][f'{p}|{s}']['E2'])) for s in scenarios]
        data[p] = np.asarray(rows)
        print(f'T{p}:', rows)
    max_d = max(a[:,0].max() for a in data.values())
    min_d = min(a[:,0].min() for a in data.values())
    max_r = max((a[:,1]+a[:,2]).max() for a in data.values())
    q = instance['vehicle_capacities']
    cap1, cap2 = 2*float(q['Q1_uniform_kg']), 4*float(q['Q2_kg'])
    threshold = cap1 if np.isclose(cap1,cap2) else None
    dmax = max(50, np.ceil(max(max_d, threshold or 0)*1.10/50)*50)
    rmax = int(max(14, 2*np.ceil((max_r+0.8)*dmax/max(min_d,1e-9)/2)))
    plt.rcParams.update({'font.family': 'Times New Roman' if any(f.name=='Times New Roman' for f in fontManager.ttflist) else 'DejaVu Serif', 'font.size': 10, 'pdf.fonttype':42, 'axes.spines.top':False})
    fig = plt.figure(figsize=(19, 10))
    panel_w, panel_h = .245, .315
    gap = .075
    top_x = .5 - (3*panel_w + 2*gap)/2
    bottom_x = .5 - (2*panel_w + gap)/2
    slots = [[top_x+j*(panel_w+gap), .575, panel_w, panel_h] for j in range(3)]
    slots += [[bottom_x+j*(panel_w+gap), .155, panel_w, panel_h] for j in range(2)]
    handles = None
    x = np.arange(len(scenarios))
    for i,(p,slot) in enumerate(zip(periods,slots)):
        ax = fig.add_axes(slot)
        d,a,b = data[p].T
        bars1 = ax.bar(x,a,.59,color=E1,label='First-echelon routes',zorder=3)
        bars2 = ax.bar(x,b,.59,bottom=a,color=E2,label='Second-echelon routes',zorder=3)
        ax.bar_label(bars1,labels=[str(int(v)) if v else '' for v in a],label_type='center',color='white',fontsize=11,fontweight='bold')
        ax.bar_label(bars2,labels=[str(int(v)) if v else '' for v in b],label_type='center',color='#252525',fontsize=11,fontweight='bold')
        ax.set_ylim(0,rmax); ax.yaxis.set_major_locator(MaxNLocator(nbins=7,integer=True))
        ax.set_ylabel('Number of routes',fontsize=10,labelpad=8)
        ax.tick_params(axis='y',pad=4)
        ax.set_xticks(x,scenarios,fontsize=9)
        ax.set_xlim(-.55,len(x)-.45)
        ax.grid(axis='y',alpha=.17,zorder=0); ax.set_axisbelow(True)
        ax.set_title(f'({chr(97+i)}) Period {p}',fontsize=13,fontweight='bold',pad=13)
        right = ax.twinx()
        right.set_ylim(0,dmax); right.set_ylabel('Total demand (cargo units)',fontsize=10,labelpad=9)
        right.tick_params(axis='y',pad=4)
        line, = right.plot(x,d,color=DEMAND,marker='o',markersize=5,linewidth=2,label='Total demand',zorder=5)
        for xi,di in zip(x,d):
            right.annotate(f'{di:.2f}',(xi,di),xytext=(0,9),textcoords='offset points',ha='center',va='bottom',fontsize=9,color=DEMAND,fontweight='bold')
        hs = [bars1,bars2,line]
        if threshold is not None:
            ref = right.axhline(threshold,color=THRESHOLD,linestyle='--',linewidth=1.2,label=f'{threshold:g}-unit threshold',zorder=1)
            hs.append(ref)
        handles=hs
    fig.legend(handles=handles,loc='lower center',bbox_to_anchor=(.5,.045),ncol=len(handles),frameon=False,fontsize=11)
    args.output.mkdir(parents=True,exist_ok=True)
    for ext in ['png','svg']:
        path=args.output/f'Figure_Demand_Route_Requirements.{ext}'
        fig.savefig(path,dpi=600 if ext=='png' else None,facecolor='white',bbox_inches='tight')
        print('Saved:',path)
    plt.close(fig)

if __name__ == '__main__':
    main()
