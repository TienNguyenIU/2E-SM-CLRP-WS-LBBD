from pathlib import Path
import json
import math
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib import font_manager

BASE = Path(__file__).resolve().parent
OUTPUT_DIR = BASE / 'figures_routes'
OUTPUT_DIR.mkdir(exist_ok=True)

SCENARIO_MODE = 'fixed'
FIXED_SCENARIO = 'SAA_122'

PERIOD_SCENARIO_MAP = {
    1: 'SAA_122',
    2: 'SAA_122',
    3: 'SAA_122',
    4: 'SAA_122',
    5: 'SAA_122',
}

SAVE_COMBINED = True
SAVE_INDIVIDUAL = False

plt.rcParams.update({
    'font.family': 'Times New Roman' if any('Times New Roman' in f.name for f in font_manager.fontManager.ttflist) else 'DejaVu Serif',
    'font.size': 11,
    'axes.titlesize': 12,
    'axes.labelsize': 11,
})

COLOR_WP_ACTIVE = '#334155'
COLOR_WP_INACTIVE = '#B8C4D6'
COLOR_DP_ACTIVE = '#0F8B7B'
COLOR_DP_INACTIVE = '#CBD5E1'
COLOR_CUSTOMER = '#64748B'
COLOR_E1 = '#475569'
ROUTE_COLORS = ['#2563EB', '#F97316', '#16A34A', '#8B5CF6', '#DC2626', '#0891B2', '#CA8A04', '#DB2777']
TEXT_ACTIVE = 'black'
TEXT_INACTIVE = '#9CA3AF'

def find_single_file(pattern: str):
    matches = list(BASE.glob(pattern))
    if not matches:
        raise FileNotFoundError(f'Cannot find file matching pattern: {pattern}')
    if len(matches) > 1:
        print(f'Warning: multiple files matched {pattern}. Using {matches[0].name}')
    return matches[0]


def load_data():
    result_path = find_single_file('result*.json')
    input_path = find_single_file('input_instance*.json')

    with result_path.open('r', encoding='utf-8') as f:
        result = json.load(f)
    with input_path.open('r', encoding='utf-8') as f:
        instance = json.load(f)

    print(f'Result file: {result_path.name}')
    print(f'Input file : {input_path.name}')
    return result, instance


def build_lookup_tables(instance):
    facilities = {f['facility_id']: f for f in instance['facilities']}
    customers = {c['customer_id']: c for c in instance['customers']}
    coords = {**{k: (v['x'], v['y']) for k, v in facilities.items()},
              **{k: (v['x'], v['y']) for k, v in customers.items()}}
    wp_ids = [f['facility_id'] for f in instance['facilities'] if f['facility_type'] == 'WP']
    dp_ids = [f['facility_id'] for f in instance['facilities'] if f['facility_type'] == 'DP']
    return facilities, customers, coords, wp_ids, dp_ids


def get_scenario_for_period(period: int):
    if SCENARIO_MODE == 'fixed':
        return FIXED_SCENARIO
    elif SCENARIO_MODE == 'custom':
        return PERIOD_SCENARIO_MAP[period]
    else:
        raise ValueError("SCENARIO_MODE must be either 'fixed' or 'custom'")


def plot_background_nodes(ax, result, coords, wp_ids, dp_ids, customers, period):
    active_design = result['facility_design'][str(period)]

    # Warehouses
    for wid in wp_ids:
        x, y = coords[wid]
        is_active = bool(active_design.get(wid, 0))
        ax.scatter(x, y, marker='s', s=180,
                   color=COLOR_WP_ACTIVE if is_active else COLOR_WP_INACTIVE,
                   zorder=4)
        ax.text(x, y + 1.8, wid,
                ha='center', va='bottom', fontsize=10,
                color=TEXT_ACTIVE if is_active else TEXT_INACTIVE,
                fontweight='bold' if is_active else 'normal')

    # Distribution platforms
    for did in dp_ids:
        x, y = coords[did]
        is_active = bool(active_design.get(did, 0))
        ax.scatter(x, y, marker='D', s=130,
                   color=COLOR_DP_ACTIVE if is_active else COLOR_DP_INACTIVE,
                   zorder=4)
        ax.text(x, y + 1.5, did,
                ha='center', va='bottom', fontsize=10,
                color=TEXT_ACTIVE if is_active else TEXT_INACTIVE,
                fontweight='bold' if is_active else 'normal')

    # Customers
    for cid, c in customers.items():
        x, y = c['x'], c['y']
        ax.scatter(x, y, marker='o', s=28, color=COLOR_CUSTOMER, alpha=0.90, zorder=3)


def plot_routes(ax, result, coords, period, scenario):
    key = f'{period}|{scenario}'
    if key not in result['routes']:
        raise KeyError(f'Route key not found: {key}')

    block = result['routes'][key]

    # First-echelon routes
    for route in block.get('E1', []):
        path = route['path']
        xs = [coords[node][0] for node in path]
        ys = [coords[node][1] for node in path]
        ax.plot(xs, ys, color=COLOR_E1, linewidth=2.4, alpha=0.95, zorder=1)

    # Second-echelon routes
    for i, route in enumerate(block.get('E2', [])):
        path = route['path']
        xs = [coords[node][0] for node in path]
        ys = [coords[node][1] for node in path]
        color = ROUTE_COLORS[i % len(ROUTE_COLORS)]
        ax.plot(xs, ys, color=color, linewidth=2.2, alpha=0.95, zorder=2)


def format_axes(ax, coords, title):
    xs = [xy[0] for xy in coords.values()]
    ys = [xy[1] for xy in coords.values()]
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)
    x_pad = 0.10 * (x_max - x_min)
    y_pad = 0.12 * (y_max - y_min)

    ax.set_xlim(x_min - x_pad, x_max + x_pad)
    ax.set_ylim(y_min - y_pad, y_max + y_pad)
    ax.set_aspect('equal')
    ax.set_xticks([])
    ax.set_yticks([])
    ax.grid(True, alpha=0.15)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.set_title(title)


def add_legend(fig):
    handles = [
        Line2D([0], [0], marker='s', color='w', markerfacecolor=COLOR_WP_ACTIVE, markersize=10, label='Warehouse platform (active)'),
        Line2D([0], [0], marker='s', color='w', markerfacecolor=COLOR_WP_INACTIVE, markersize=10, label='Warehouse platform (inactive)'),
        Line2D([0], [0], marker='D', color='w', markerfacecolor=COLOR_DP_ACTIVE, markersize=9, label='Distribution platform (active)'),
        Line2D([0], [0], marker='D', color='w', markerfacecolor=COLOR_DP_INACTIVE, markersize=9, label='Distribution platform (inactive)'),
        Line2D([0], [0], marker='o', color='w', markerfacecolor=COLOR_CUSTOMER, markersize=7, label='Customer'),
        Line2D([0], [0], color=COLOR_E1, lw=2.4, label='First-echelon route'),
        Line2D([0], [0], color=ROUTE_COLORS[0], lw=2.2, label='Second-echelon route'),
    ]
    fig.legend(handles=handles, loc='lower center', ncol=4, frameon=False, bbox_to_anchor=(0.5, 0.02))


def make_combined_figure(result, instance):
    facilities, customers, coords, wp_ids, dp_ids = build_lookup_tables(instance)
    periods = sorted(int(p) for p in result['facility_design'].keys())

    fig, axes = plt.subplots(2, 3, figsize=(18, 10))
    axes = axes.flatten()

    for idx, period in enumerate(periods):
        scenario = get_scenario_for_period(period)
        ax = axes[idx]
        plot_background_nodes(ax, result, coords, wp_ids, dp_ids, customers, period)
        plot_routes(ax, result, coords, period, scenario)
        format_axes(ax, coords, f'T{period} ({scenario})')

    # remove last empty subplot
    for idx in range(len(periods), len(axes)):
        fig.delaxes(axes[idx])

    scenario_note = FIXED_SCENARIO if SCENARIO_MODE == 'fixed' else 'custom scenario selection'
    fig.suptitle(f'Baseline routing visualization by planning period ({scenario_note})', fontsize=15, y=0.98)
    add_legend(fig)
    fig.tight_layout(rect=[0, 0.08, 1, 0.95])

    out_png = OUTPUT_DIR / 'Figure_Routing_By_Period.png'
    out_pdf = OUTPUT_DIR / 'Figure_Routing_By_Period.pdf'
    fig.savefig(out_png, dpi=600, bbox_inches='tight', facecolor='white')
    fig.savefig(out_pdf, bbox_inches='tight', facecolor='white')
    plt.close(fig)
    print(f'Saved: {out_png}')
    print(f'Saved: {out_pdf}')


def make_individual_figures(result, instance):
    facilities, customers, coords, wp_ids, dp_ids = build_lookup_tables(instance)
    periods = sorted(int(p) for p in result['facility_design'].keys())

    for period in periods:
        scenario = get_scenario_for_period(period)
        fig, ax = plt.subplots(figsize=(7.5, 7.5))
        plot_background_nodes(ax, result, coords, wp_ids, dp_ids, customers, period)
        plot_routes(ax, result, coords, period, scenario)
        format_axes(ax, coords, f'Period {period} ({scenario})')
        fig.tight_layout()

        out_png = OUTPUT_DIR / f'Route_Period_{period}.png'
        out_pdf = OUTPUT_DIR / f'Route_Period_{period}.pdf'
        fig.savefig(out_png, dpi=600, bbox_inches='tight', facecolor='white')
        fig.savefig(out_pdf, bbox_inches='tight', facecolor='white')
        plt.close(fig)
        print(f'Saved: {out_png}')
        print(f'Saved: {out_pdf}')


def main():
    result, instance = load_data()

    available_scenarios = sorted({k.split('|')[1] for k in result['routes'].keys()})
    print('Available scenarios:', available_scenarios)

    if SCENARIO_MODE == 'fixed' and FIXED_SCENARIO not in available_scenarios:
        raise ValueError(f'FIXED_SCENARIO={FIXED_SCENARIO} not found in result routes.')

    if SAVE_COMBINED:
        make_combined_figure(result, instance)
    if SAVE_INDIVIDUAL:
        make_individual_figures(result, instance)


if __name__ == '__main__':
    main()
