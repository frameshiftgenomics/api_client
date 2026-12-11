import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, warning

def main():

  # Parse the command line
  args = parse_command_line()

  api_mosaic = init(args)

  run = api_mosaic.get_simpheny_run(args.run_id)
  if args.raw_output:
    print(run)
    return

  report = run.get('report') or {}
  print(f'Run {run["id"]}: {run["status"]} ({run["run_date"]}, {run["reference_set"]})')
  if run.get('simpheny_version'):
    print(f'  SimPheny version: {run["simpheny_version"]}')
  if run.get('notes'):
    print(f'  Notes: {run["notes"]}')
  if run['status'] == 'failed':
    print(f'  Error: {report.get("error")}')
    return
  if run['status'] != 'complete':
    print('  The load has not finished yet')
    return

  print(f'  Rows read:     {report.get("rows_read")}')
  print(f'  Rows loaded:   {report.get("rows_loaded")}')
  print(f'  Rows rejected: {report.get("rows_rejected")}')
  print(f'  Rows warned:   {report.get("rows_warned")}')
  print(f'  Log base:      {report.get("log_base")}')
  print(f'  Coverage:      {report.get("coverage")} ({report.get("projects_covered")} projects)')
  print(f'  Genes loaded:  {report.get("genes_loaded")}')

  for rejected in report.get('rejected') or []:
    warning(f'line {rejected["line"]} rejected: {rejected["reason"]}')
  for label, key in [('Uncovered query ids', 'uncovered_query_ids'), ('Unresolved genes', 'unresolved_genes'), ('Unresolved matched ids', 'unresolved_matched_ids')]:
    if report.get(key):
      print(f'  {label}: {", ".join(report[key])}')

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.required.add_argument('--run_id', '-r', required = True, metavar = 'integer', help = 'The SimPheny run id')
  groups.display.add_argument('--raw_output', '-ro', required = False, action = 'store_true', help = 'Print the full run, including every warning')

  return parser.parse_args()

if __name__ == "__main__":
  main()
