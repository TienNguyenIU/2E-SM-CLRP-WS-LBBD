from pathlib import Path
import argparse
import json
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.font_manager import fontManager
from matplotlib.ticker import MaxNLocator
from matplotlib.patches import Patch
from matplotlib.lines import Line2D

BASE = Path(__file__).resolve().parent
COLORS = [(' #244B83'.strip(), '#BDD1E7'), ('#D58B32', '#F9DFB9')]
DEMAND_COLOR = '#A03C28'

def locate(stem, explicit):
    if explicit is not None:
        return Path(explicit)
    exact = BASE / f'{stem}.json'
    if exact.is_file():
        return exact
    matches = sorted(BASE.glob(f'{stem}*.json'))
    if len(matches) != 1:
        raise ValueError(f'Expected one {stem} JSON; found {len(matches)}. Use --input or --result.')
    return matches[0]

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path)
    parser.add_argument('--result', type=Path)
    parser.add_argument('--output', type=Path, default=BASE/'figures_transportation_utilization')
    args = parser.parse_args()
    inp = json.loads(locate('input_instance', args.input).read_text(encoding='utf-8-sig'))
    res = json.loads(locate('result', args.result).read_text(encoding='utf-8-sig'))
    q = np.array([inp['vehicle_capacities']['Q1_uniform_kg'], inp['vehicle_capacities']['Q2_kg']], dtype=float)
    scenarios = sorted(s['scenario_id'] for s in inp['scenarios'])
    demands = {(int(p['period']),s['scenario_id']):p['demand'] for s in inp['scenarios'] for p in s['periods']}
    periods = sorted({t for t,s in demands})
    if len(periods)!=5: raise ValueError('The 3–2 layout requires five periods.')
    data = {}
    for t in periods:
        rows=[]
        for s in scenarios:
            dd=demands[t,s]; d=sum(dd.values()); block=res['routes'][f'{t}|{s}']
            n=np.array([len(block['E1']),len(block['E2'])]); cap=n*q
            loads=np.array([sum(sum(r['deliveries'].values()) for r in block['E1']),sum(dd[c] for r in block['E2'] for c in r['path'] if c in dd)])
            if not np.allclose(loads,d,atol=1e-6,rtol=1e-9) or np.any(loads>cap+1e-6) or np.any(cap<=0):
                raise ValueError(f'Unexpected throughput or capacity for {t}|{s}: {loads}, {cap}, demand {d}')
            rows.append((d,cap,loads))
        data[t]=rows
    min_d=min(r[0] for rows in data.values() for r in rows)
    max_d=max(r[0] for rows in data.values() for r in rows)
    max_cap=max(max(r[1]) for rows in data.values() for r in rows)
    right_max=np.ceil(max_d*1.13/50)*50
    left_max=np.ceil(max(max_cap*1.2, (max_cap+35)*right_max/min_d)/100)*100
    plt.rcParams.update({'font.family':'Times New Roman' if any(f.name=='Times New Roman' for f in fontManager.ttflist) else 'DejaVu Serif','font.size':10,'axes.spines.top':False,'svg.fonttype':'none'})
    fig=plt.figure(figsize=(22,11))
    w,h,gap=.235,.32,.087
    positions=[[.5-(3*w+2*gap)/2+j*(w+gap),.575,w,h] for j in range(3)]
    positions += [[.5-(2*w+gap)/2+j*(w+gap),.15,w,h] for j in range(2)]
    x=np.arange(len(scenarios)); bw=.34
    for i,t in enumerate(periods):
        ax=fig.add_axes(positions[i]); right=ax.twinx()
        rows=data[t]; d=np.array([r[0] for r in rows]); caps=np.stack([r[1] for r in rows]); loads=np.stack([r[2] for r in rows])
        ax.set_ylim(0,left_max); right.set_ylim(0,right_max)
        ax.set_xlim(-.55,len(x)-.45)
        ax.set_ylabel('Transportation capacity (cargo units)',labelpad=7)
        right.set_ylabel('Total demand (cargo units)',labelpad=7)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=7,integer=True)); right.yaxis.set_major_locator(MaxNLocator(nbins=7,integer=True))
        ax.grid(axis='y',alpha=.15); ax.set_axisbelow(True)
        ax.set_xticks(x,scenarios,fontsize=9); ax.tick_params(axis='x',length=0,pad=16)
        ax.set_title(f'({chr(97+i)}) Period {t}',fontsize=13,fontweight='bold',pad=12)
        for e,(dark,light) in enumerate(COLORS):
            xx=x+(-1 if e==0 else 1)*.19; used=loads[:,e]; cap=caps[:,e]; unused=np.maximum(0,cap-used); ratio=100*used/cap
            ax.bar(xx,used,bw,color=dark,zorder=3); ax.bar(xx,unused,bw,bottom=used,color=light,zorder=3)
            for j,z in enumerate(xx):
                ax.text(z,used[j]/2,f'{ratio[j]:.1f}%',ha='center',va='center',fontsize=7.0,fontweight='bold',color='white' if e==0 else '#222222')
                if unused[j]/left_max*h*11*72 >= 13:
                    ax.text(z,used[j]+unused[j]/2,f'{100-ratio[j]:.1f}%',ha='center',va='center',fontsize=8.5,color='#222222')
                else:
                    ax.annotate(f'{100-ratio[j]:.1f}%',(z,cap[j]),xytext=(0,3),textcoords='offset points',ha='center',va='bottom',fontsize=8,color=dark)
                ax.text(z,-.028,f'E{e+1}',transform=ax.get_xaxis_transform(),ha='center',va='top',fontsize=8)
        right.plot(x,d,color=DEMAND_COLOR,marker='o',markersize=5,linewidth=2,zorder=5)
        for xi,di in zip(x,d):
            right.annotate(f'{di:.2f}',(xi,di),xytext=(0,7),textcoords='offset points',ha='center',va='bottom',fontsize=9,color=DEMAND_COLOR,fontweight='bold')
    handles=[Patch(facecolor=c,label=l) for c,l in [(COLORS[0][0],'E1 utilized capacity'),(COLORS[0][1],'E1 unused capacity'),(COLORS[1][0],'E2 utilized capacity'),(COLORS[1][1],'E2 unused capacity')]]
    handles.append(Line2D([0],[0],color=DEMAND_COLOR,marker='o',label='Total realized demand'))
    fig.legend(handles=handles,loc='lower center',bbox_to_anchor=(.5,.045),ncol=5,frameon=False,fontsize=11)
    args.output.mkdir(parents=True,exist_ok=True)
    for ext in ('png','svg'):
        fig.savefig(args.output/f'Figure_Transportation_Utilization.{ext}',dpi=600,facecolor='white',bbox_inches='tight')
    plt.close(fig)
    print('Saved to',args.output)
if __name__=='__main__': main()
