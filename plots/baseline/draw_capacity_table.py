from pathlib import Path
from collections import defaultdict, Counter
import json
import argparse
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side, PatternFill

BASE = Path(__file__).resolve().parent
PERIOD = 3
SCENARIO = 'SAA_122'
DIGITS = 5

def find_json(stem):
    exact = BASE / f'{stem}.json'
    if exact.is_file():
        return exact
    matches = sorted(BASE.glob(f'{stem}*.json'))
    if len(matches) != 1:
        raise FileNotFoundError(f'Expected one {stem}*.json in {BASE}; found {len(matches)}')
    return matches[0]

def export(result_path, input_path, period, scenario):
    result = json.loads(result_path.read_text(encoding='utf-8'))
    instance = json.loads(input_path.read_text(encoding='utf-8'))
    key = f'{period}|{scenario}'
    if key not in result['routes']:
        available = [k for k in result['routes'] if k.startswith(f'{period}|')]
        raise ValueError(f'Route block {key} not found. Available: {available}')
    block = result['routes'][key]
    s = next(s for s in instance['scenarios'] if s['scenario_id'] == scenario)
    demand = next(p['demand'] for p in s['periods'] if p['period'] == period)
    caps = instance['vehicle_capacities']
    q1, q2 = caps['Q1_uniform_kg'], caps['Q2_kg']
    inbound, outbound = defaultdict(float), defaultdict(float)
    route_rows = {'E1': [], 'E2': []}
    coverage = Counter()
    def allocation(items):
        return '\n'.join(f'{node}: {qty:.{DIGITS}f}' for node, qty in items)
    for i, r in enumerate(block['E1'], 1):
        items = list(r['deliveries'].items())
        load = sum(q for _, q in items)
        outbound[r['wp']] += load
        for node, qty in items:
            inbound[node] += qty
        route_rows['E1'].append(['E1', f'R{i}', q1, allocation(items), load, load])
    for i, r in enumerate(block['E2'], 1):
        customers = r['path'][1:-1]
        items = [(c, demand[c]) for c in customers]
        coverage.update(customers)
        load = sum(q for _, q in items)
        outbound[r['dp']] += load
        route_rows['E2'].append(['E2', f'R{i}', q2, allocation(items), load, load])
    wb = Workbook()
    ws = wb.active
    ws.title = 'Capacity and demand'
    ws.append([f'Facility and vehicle capacity, flow balance and demand fulfillment (period {period}, {scenario}; cargo units)'])
    ws.merge_cells('A1:F1')
    ws.append(['Echelon', 'Facility / Route', 'Capacity', 'Delivery allocation', 'Inbound / Initial load', 'Outbound / Delivered'])
    sections = []
    def section(title):
        ws.append([title]); n = ws.max_row; ws.merge_cells(start_row=n,start_column=1,end_row=n,end_column=6); sections.append(n)
    section('Facility capacity and flow balance')
    for f in instance['facilities']:
        node = f['facility_id']; wp = node.startswith('WP')
        ws.append(['E1' if wp else 'E2', node, f['capacity'], '—', 'N/A' if wp else inbound[node], outbound[node]])
    for echelon in ('E1','E2'):
        section(f'{echelon} vehicle capacity and delivery allocation')
        for row in route_rows[echelon]:
            ws.append(row)
    line = Side(style='thin', color='808080')
    for row in ws.iter_rows():
        n = row[0].row
        for cell in row:
            cell.font = Font(name='Times New Roman', size=11, bold=n==2 or n in sections, italic=n==1)
            cell.alignment = Alignment(horizontal='left' if cell.column in (1,2,4) or n in sections else 'center', vertical='center', wrap_text=True)
            if n>1:
                cell.border = Border(left=line,right=line,top=line,bottom=line)
            if n==2 or n in sections:
                cell.fill = PatternFill('solid', fgColor='E7E7E7')
            if isinstance(cell.value,(float,int)):
                cell.number_format = 'General'
        text = str(row[3].value or '')
        ws.row_dimensions[n].height = max(20, 15*(text.count('\n')+1)+5)
    ws.row_dimensions[1].height = 32
    ws.row_dimensions[2].height = 32
    for col,width in zip('ABCDEF',[12,19,13,25,23,24]):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = 'C3'
    ws.sheet_view.showGridLines = False
    ws.print_options.horizontalCentered = True
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = '1:2'
    output = result_path.parent / f'Capacity_Table_t{period}_{scenario}.xlsx'
    wb.save(output)
    print(f'Saved: {output}')
    print(f'Customer coverage: {sum(coverage.values())}/{len(demand)} visits; exact coverage: {coverage == Counter(demand.keys())}')
    print(f'E1 routes: {len(route_rows["E1"])}; E2 routes: {len(route_rows["E2"])}')
    return output

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--period', type=int, default=PERIOD)
    parser.add_argument('--scenario', default=SCENARIO)
    parser.add_argument('--result', type=Path)
    parser.add_argument('--input', type=Path)
    args = parser.parse_args()
    export(args.result or find_json('result'), args.input or find_json('input_instance'), args.period, args.scenario)
