from pathlib import Path
import json
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from matplotlib.ticker import StrMethodFormatter
from matplotlib import font_manager

BASE = Path(__file__).resolve().parent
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
OUT = BASE / 'figures_labeled'
OUT.mkdir(exist_ok=True)
with RESULT.open(encoding='utf-8') as f:
    result = json.load(f)
with INPUT.open(encoding='utf-8') as f:
    instance = json.load(f)

prob = {s['scenario_id']: s['probability'] for s in instance['scenarios']}
assert np.isclose(sum(prob.values()), 1)
assert result['audit']['valid'], 'Solution audit failed'
wC = instance['weighted_sum']['w_C']
wE = instance['weighted_sum']['w_E']
rows = []
previous = {}
for t in sorted(map(int, result['facility_design'])):
    current = result['facility_design'][str(t)]
    row = {'Period': f'T{t}'}
    row['Opening'] = sum(f['opening_cost'][t-1] for f in instance['facilities'] if current[f['facility_id']] and not previous.get(f['facility_id'], 0))
    row['Operating'] = sum(f['operating_cost'][t-1] for f in instance['facilities'] if current[f['facility_id']])
    row['Closing'] = sum(f['closing_cost'][t-1] for f in instance['facilities'] if previous.get(f['facility_id'], 0) and not current[f['facility_id']])
    blocks = [b for b in result['audit']['blocks'].values() if b['period'] == t]
    assert len(blocks) == len(prob) and {b['scenario'] for b in blocks} == set(prob)
    for field in ['E1money', 'E2money', 'E1CO2', 'E2CO2']:
        row[field] = sum(prob[b['scenario']] * b['components'][field] for b in blocks)
    rows.append(row)
    previous = current

df = pd.DataFrame(rows).set_index('Period')
cost_cols = ['Opening', 'Operating', 'Closing', 'E1money', 'E2money']
emission_cols = ['E1CO2', 'E2CO2']
df['Total cost'] = df[cost_cols].sum(axis=1)
df['Total CO2'] = df[emission_cols].sum(axis=1)
df['Weighted objective'] = wC*df['Total cost'] + wE*df['Total CO2']
C, E = df[['Total cost', 'Total CO2']].sum()
Z = wC*C + wE*E
a = result['audit']['components']
for k in ['E1money','E2money','E1CO2','E2CO2']:
    assert np.isclose(df[k].sum(), a[k], rtol=1e-9, atol=1e-6), k
assert np.isclose(df[['Opening','Operating','Closing']].sum().sum(), a['FacilityMoney'])
assert np.isclose(C, a['total_cost']) and np.isclose(E, a['total_co2'])
assert np.isclose(Z, result['UB'], rtol=1e-9, atol=1e-6)
print(df.round(2).to_string())
df.to_csv(OUT/'baseline_period_data.csv', float_format='%.10f')

font = 'Times New Roman' if any(f.name == 'Times New Roman' for f in font_manager.fontManager.ttflist) else 'DejaVu Serif'
plt.rcParams.update({'font.family':font, 'font.size':11, 'axes.titlesize':12, 'axes.labelsize':11, 'figure.facecolor':'white', 'axes.spines.top':False, 'axes.spines.right':False, 'pdf.fonttype':42})
BLUE, TEAL, ORANGE = '#244B83', '#16847A', '#D58B32'
colors = ['#244B83','#79A6D2','#9CA3AF',TEAL,ORANGE]
labels = ['Facility opening','Facility operating','Facility closing','First-echelon transport','Second-echelon transport']

def save(fig, name):
    fig.savefig(OUT/f'{name}.png', dpi=600, bbox_inches='tight', facecolor='white')
    fig.savefig(OUT/f'{name}.pdf', bbox_inches='tight', facecolor='white')
    plt.close(fig)

def contrast(color):
    from matplotlib.colors import to_rgb
    rgb = np.array(to_rgb(color))
    lin = np.where(rgb <= .04045, rgb / 12.92, ((rgb + .055) / 1.055)**2.4)
    lum = np.dot(lin, [.2126, .7152, .0722])
    return 'white' if lum < .179 else '#111111'

def donut(ax, values, labels, colors, center, digits=2):
    keep = [(v,l,c) for v,l,c in zip(values,labels,colors) if v>0]
    v,l,c = zip(*keep)
    wedges, _ = ax.pie(v, colors=c, startangle=90, counterclock=False,
                       wedgeprops={'width':.46,'edgecolor':'white'})
    total = sum(v)
    for wedge, value, color in zip(wedges, v, c):
        angle = np.deg2rad((wedge.theta1+wedge.theta2)/2)
        share = value/total
        text = f'{value:,.{digits}f}\n({share:.1%})'
        if share >= .065:
            ax.text(.77*np.cos(angle), .77*np.sin(angle), text,
                    ha='center', va='center', fontsize=9 if share >= .2 else 7.5,
                    color=contrast(color))
        else:
            ax.annotate(text, xy=(np.cos(angle),np.sin(angle)),
                        xytext=(1.22*np.cos(angle),1.22*np.sin(angle)),
                        ha='left' if np.cos(angle)>0 else 'right', va='center', fontsize=6,
                        arrowprops={'arrowstyle':'-', 'lw':.5})
    ax.text(0,0,center,ha='center',va='center',fontsize=12,fontweight='bold')
    ax.set_aspect('equal')

def stacked(ax, cols, labels, colors, ylabel, digits):
    x = np.arange(len(df)); bottom = np.zeros(len(df))
    segments = []
    for col,label,color in zip(cols,labels,colors):
        values = df[col].to_numpy()
        if np.allclose(values,0): continue
        bars = ax.bar(x,values,bottom=bottom,width=.72,color=color,label=label,
                      edgecolor='white',linewidth=.4)
        segments.extend((bar,value,color) for bar,value in zip(bars,values) if value>0)
        bottom += values
    for i,v in enumerate(bottom):
        ax.text(i,v+max(bottom)*.025,f'{v:,.{digits}f}',ha='center',fontsize=9)
    ax.set_xticks(x, [rf'$t_{{{p[1:]}}}$' for p in df.index])
    ax.set_xlabel('Planning period')
    ax.set_ylabel(ylabel)    
    ax.set_ylim(0,max(bottom)*1.16); ax.yaxis.set_major_formatter(StrMethodFormatter('{x:,.0f}'))
    ax.grid(axis='y',alpha=.2); ax.set_axisbelow(True)
    ax.figure.canvas.draw()
    for bar,value,color in segments:
        x0,y0 = bar.get_x(),bar.get_y()
        h,w = bar.get_height(),bar.get_width()
        lo,hi = ax.transData.transform([(x0,y0),(x0+w,y0+h)])
        width_pt,height_pt = (hi-lo)*72/ax.figure.dpi
        text = f'{value:,.{digits}f}'
        fs = min(10, height_pt*.70, width_pt/(max(len(text),1)*.62))
        ax.text(x0+w/2,y0+h/2,text,ha='center',va='center',
                fontsize=max(2.5,fs),color=contrast(color),fontweight='medium')

def shared_legend(fig, ax, ncol):
    handles, labs=ax.get_legend_handles_labels()
    fig.legend(handles,labs,loc='lower center',bbox_to_anchor=(.5,.01),ncol=ncol,frameon=False,fontsize=10)

# Figure 1: Overall weighted objective
fig,ax=plt.subplots(figsize=(10,3.5))
fig.subplots_adjust(top=.58,bottom=.22,left=.06,right=.94)
for x, label, value in [(0.18,'Weighted objective',f'{Z:,.2f}'),(.50,'Total cost (USD)',f'{C:,.2f}'),(.82,'Total emissions (kg CO₂)',f'{E:,.2f}')]:
    fig.text(x,.87,label,ha='center',fontsize=11)
    fig.text(x,.74,value,ha='center',fontsize=19,fontweight='bold')
left=0
for value,color,label in [(wC*C,BLUE,'Economic contribution'),(wE*E,TEAL,'Weighted environmental contribution')]:
    ax.barh(0,value,left=left,color=color,height=.45,label=label)
    ax.text(left+value/2,0,f'{value:,.2f}\n({value/Z:.2%})',ha='center',va='center',color='white',fontweight='bold')
    left+=value
ax.set_xlim(0,Z);ax.set_ylim(-.4,.4);ax.axis('off')
ax.legend(loc='upper center',bbox_to_anchor=(.5,-.04),ncol=2,frameon=False,fontsize=10)
save(fig,'Figure_1_Overall_Objective')

# Figure 2: Economic performance
fig,(ax1,ax2)=plt.subplots(1,2,figsize=(12,5.5),gridspec_kw={'width_ratios':[1,1.55]})
donut(ax1,df[cost_cols].sum(),labels,colors,f'${C:,.2f}\nTotal cost')
ax1.set_title('(a) Horizon-level')
fig.subplots_adjust(left=.05,right=.98,top=.90,bottom=.22,wspace=.35)
stacked(ax2,cost_cols,labels,colors,'Expected cost (nominal USD)',2)
ax2.set_title('(b) Period-level')
fig.subplots_adjust(left=.05,right=.98,top=.90,bottom=.22,wspace=.35)
shared_legend(fig,ax2,2)
save(fig,'Figure_2_Economic_Performance')

# Figure 3: Environmental performance
fig,(ax1,ax2)=plt.subplots(1,2,figsize=(12,5.5),gridspec_kw={'width_ratios':[1,1.55]})
elabels=['First echelon','Second echelon']; ecolors=[TEAL,ORANGE]
donut(ax1,df[emission_cols].sum(),elabels,ecolors,f'{E:,.2f}\nkg CO₂')
ax1.set_title('(a) Horizon-level')
fig.subplots_adjust(left=.05,right=.98,top=.90,bottom=.19,wspace=.35)
stacked(ax2,emission_cols,elabels,ecolors,'Expected emissions (kg CO₂)',2)
ax2.set_title('(b) Period-level')
fig.subplots_adjust(left=.05,right=.98,top=.90,bottom=.19,wspace=.35)
shared_legend(fig,ax2,2)
save(fig,'Figure_3_Environmental_Performance')
print(f'Figures and CSV saved to {OUT}')
