import argparse
import json
import os
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter, MaxNLocator
import numpy as np
import pandas as pd

DEFAULT_ROOT = Path(__file__).resolve().parent
NETWORK = [('4-8-15', '4.3.1 Network Size/4-8-15-5')] + [(s, f'4.3.1 Network Size/{s}-5') for s in ['4-12-15', '4-8-20', '4-12-20', '4-16-20']]
SCENARIOS = [(f'N{n}', f'4.3.2 Stochastic Scenarios/N{n}') for n in [5, 10, 15, 25]]


def resolve_case(root, relative):
    candidates = [root / relative]
    if relative in ('4.3.1 Network Size/4-8-15-5', '4.3.2 Stochastic Scenarios/N5'):
        candidates += [root / NETWORK[0][1], root / '4.3.2 Stochastic Scenarios/N5', root.parent / '4.2.2 LBBD verification/4-8-15-5']
    for path in candidates:
        if (path / 'bounds.json').is_file() and (path / 'iterations.csv').is_file():
            return path
    raise FileNotFoundError('Missing bounds.json or iterations.csv. Checked: ' + '; '.join(map(str, candidates)))


COLORS = {'Master': '#457b9d', 'LP': '#e9b872', 'BCP': '#579781', 'Other': '#a1a1aa'}
RUNTIME_COLOR = '#579781'
LINE = '#d28a37'
plt.rcParams.update({'font.family': 'serif', 'font.serif': ['Times New Roman', 'Liberation Serif', 'DejaVu Serif'], 'font.size': 12, 'axes.spines.top': False, 'axes.labelsize': 12, 'legend.fontsize': 11, 'savefig.facecolor': 'white'})


def load_results(root, specs):
    rows = []
    for label, prefix in specs:
        case = resolve_case(root, prefix)
        bounds = json.loads((case / 'bounds.json').read_text(encoding='utf-8'))
        logs = pd.read_csv(case / 'iterations.csv')
        runtime = float(bounds['elapsed_seconds'])
        stage_times = logs[['master_seconds', 'lp_stage_seconds', 'bcp_stage_seconds']].sum().to_numpy(dtype=float)
        other = runtime - stage_times.sum()
        if runtime <= 0 or other < -0.01 or np.any(stage_times < 0):
            raise ValueError(f'Inconsistent timing data for {label}: {runtime}, {stage_times}')
        rows.append([label, runtime, int(bounds['completed_iterations']), *stage_times, max(0., other)])
    return pd.DataFrame(rows, columns=['Instance', 'Runtime', 'Iterations', 'Master', 'LP', 'BCP', 'Other'])


def save(fig, out, name):
    fig.savefig(out / f'{name}.png', dpi=300, bbox_inches='tight')
    fig.savefig(out / f'{name}.svg', bbox_inches='tight')
    plt.close(fig)
    print(f"Saved: {out / (name + chr(46) + 'png')}", flush=True)


def performance(df, xlabel, out, name):
    fig, ax = plt.subplots(figsize=(8.5, 4.5), layout='constrained')
    x = np.arange(len(df))
    bars = ax.bar(x, df.Runtime, color=RUNTIME_COLOR, width=.48, label='Total runtime', zorder=3)
    ax.set_ylabel('Computational time (s)')
    ax.set_xlabel(xlabel)
    ax.set_xticks(x, df.Instance)
    ax.set_ylim(0, max(df.Runtime) * 1.20)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
    ax.grid(axis='y', alpha=.20, zorder=0)
    ax.spines['right'].set_visible(False)
    ax2 = ax.twinx()
    line, = ax2.plot(x, df.Iterations, color=LINE, marker='o', markersize=6, linewidth=2, label='LBBD iterations', zorder=4)
    ax2.set_ylabel('Number of completed iterations')
    ax2.set_ylim(0, max(df.Iterations) * 1.30)
    ax2.yaxis.set_major_locator(MaxNLocator(nbins=5, integer=True))
    ax.legend([bars, line], ['Total runtime', 'LBBD iterations'], loc='upper center', bbox_to_anchor=(.5, 1.13), ncol=2, frameon=False)
    ax.bar_label(bars, labels=[f'{v:,.2f} s' for v in df.Runtime], padding=5, fontsize=10)
    for i, (runtime, iterations) in enumerate(zip(df.Runtime, df.Iterations)):
        bar_y = ax.transData.transform((i, runtime))[1]
        line_y = ax2.transData.transform((i, iterations))[1]
        offset = (0, -14) if abs(bar_y - line_y) < 28 else (0, 8)
        ax2.annotate(str(iterations), (i, iterations), xytext=offset,
                     textcoords='offset points', ha='center', va='center',
                     fontsize=10, color=LINE, fontweight='bold',
                     bbox=dict(facecolor='white', edgecolor='none', alpha=.85, pad=1))
    save(fig, out, name)


def distribution(df, xlabel, out, name):
    fig, ax = plt.subplots(figsize=(8.5, 4.5), layout='constrained')
    y = np.arange(len(df))
    left = np.zeros(len(df))
    for stage, color in COLORS.items():
        pct = 100 * df[stage].to_numpy() / df.Runtime.to_numpy()
        ax.barh(y, pct, left=left, height=.56, color=color, label="Unattributed Time" if stage == "Other" else stage, zorder=3)
        for i, v in enumerate(pct):
            if v >= 8:
                ax.text(left[i] + v/2, i, f'{v:.1f}%', ha='center', va='center', fontsize=11, color='white' if stage in ('Master', 'BCP') else '#252525')
        left += pct
    ax.set_yticks(y, df.Instance)
    ax.invert_yaxis()
    ax.set_xlim(0, 100)
    ax.set_xticks([0, 25, 50, 75, 100])
    ax.xaxis.set_major_formatter(PercentFormatter(xmax=100, decimals=0))
    ax.set_xlabel('Share of total computational time (%)')
    ax.set_ylabel(xlabel)
    ax.grid(axis='x', alpha=.20, zorder=0)
    ax.spines['right'].set_visible(False)
    ax.legend(loc='upper center', bbox_to_anchor=(.5, 1.13), ncol=4, frameon=False)
    save(fig, out, name)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT, help='Path to the extracted 4.3 scale folder')
    parser.add_argument('--out', type=Path, default=None, help='Output folder (default: ROOT/scalability_figures)')
    args = parser.parse_args()
    args.root = args.root.resolve()
    if not args.root.is_dir():
        parser.error(f"Input folder not found: {args.root}. Use --root to specify the actual path.")
    args.out = (args.out if args.out is not None else args.root / 'scalability_figures').resolve()
    print(f"Input: {args.root}\nOutput: {args.out}", flush=True)
    datasets = [(load_results(args.root, specs), xlabel, prefix) for specs, xlabel, prefix in [(NETWORK, 'Network configuration (WPs-DPs-Customers)', 'network'), (SCENARIOS, 'Scenario configuration', 'scenario')]]
    args.out.mkdir(parents=True, exist_ok=True)
    for df, xlabel, prefix in datasets:
        performance(df, xlabel, args.out, prefix + '_a_runtime_iterations')
        distribution(df, 'Network configuration' if prefix == 'network' else xlabel, args.out, prefix + '_b_time_distribution')
        df.to_csv(args.out / (prefix + '_data.csv'), index=False)
    print(f'Four figures (PNG and SVG) and two data tables saved to {args.out}')
    print('Unattributed Time = elapsed runtime not attributed to the three logged stages.')
    if os.name == "nt":
        try:
            os.startfile(str(args.out))
        except OSError as exc:
            print(f"Cannot open Explorer automatically: {exc}")


if __name__ == '__main__':
    main()
