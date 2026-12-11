import csv
import datetime
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail, warning

# The columns Mosaic reads from a run (headers are matched with case ignored)
required_columns = ['patient', 'dx_match', 'jaccard_score', 'gene_hit', 'exomiser_rank', 'pheno_p', 'gene_p', 'log(pheno_p)', 'log(gene_p)', 'ebm_combined_p', 'simpheny_score']

# How long to wait for the queued load before giving up, and how often to check
wait_timeout = 1800
wait_interval = 10

def main():

  # Parse the command line
  args = parse_command_line()

  # Check the run date is a real date before uploading anything
  try:
    datetime.datetime.strptime(args.run_date, '%Y-%m-%d')
  except ValueError:
    fail(f'--run_date must be YYYY-MM-DD, not {args.run_date}')

  covered_query_ids = read_covered_query_ids(args.covered_query_ids) if args.covered_query_ids else None

  api_mosaic = init(args)

  # Mosaic reads the run as comma separated, so a tab separated file is converted first
  with tempfile.TemporaryDirectory() as temp_dir:
    upload_path = prepare_file(args.file, temp_dir)
    response = api_mosaic.post_simpheny_run(upload_path, args.run_date, args.reference_set, simpheny_version = args.simpheny_version, notes = args.notes, covered_query_ids = covered_query_ids)

  print(response['message'])
  if not args.wait:
    print(f'Check the load with: simpheny/get_simpheny_run.py -c {args.client_config} -r {response["run_id"]}')
    return

  run = wait_for_run(api_mosaic, response['run_id'])
  print_run(run, args.raw_output)
  if run['status'] != 'complete':
    exit(1)

# Read the header and convert the file to comma separated if it isn't already. Returns the path to upload
def prepare_file(file_path, temp_dir):
  if not os.path.isfile(file_path):
    fail(f'File {file_path} does not exist')

  with open(file_path, newline = '', encoding = 'utf-8-sig') as handle:
    header_line = handle.readline()
    delimiter = '\t' if '\t' in header_line else ','
    handle.seek(0)
    rows = list(csv.reader(handle, delimiter = delimiter))

  if not rows:
    fail(f'File {file_path} is empty')

  header = [column.strip().lower() for column in rows[0]]
  missing = [column for column in required_columns if column not in header]
  if missing:
    fail(f'File {file_path} is missing the column(s): {", ".join(missing)}')
  if len(rows) == 1:
    fail(f'File {file_path} has a header but no rows')

  if delimiter == ',':
    return file_path

  # Keep the file's own name, with a csv extension, so the run's upload is recognisable on the server
  csv_path = os.path.join(temp_dir, os.path.splitext(os.path.basename(file_path))[0] + '.csv')
  with open(csv_path, 'w', newline = '') as handle:
    csv.writer(handle).writerows(rows)
  print(f'Converted {file_path} from tab separated to comma separated ({len(rows) - 1} rows)')

  return csv_path

# Read the UDN ids the run covered: one per line, or comma separated
def read_covered_query_ids(file_path):
  if not os.path.isfile(file_path):
    fail(f'File {file_path} does not exist')

  with open(file_path) as handle:
    ids = [value.strip() for value in handle.read().replace(',', '\n').splitlines()]

  ids = list(dict.fromkeys(value for value in ids if value))
  if not ids:
    fail(f'File {file_path} contains no ids')

  return ids

# Poll the run until the queued load finishes
def wait_for_run(api_mosaic, run_id):
  waited = 0
  while True:
    run = api_mosaic.get_simpheny_run(run_id)
    if run['status'] in ['complete', 'failed']:
      return run
    if waited >= wait_timeout:
      fail(f'Run {run_id} is still {run["status"]} after {wait_timeout} seconds; check it later with simpheny/get_simpheny_run.py')

    time.sleep(wait_interval)
    waited += wait_interval

# Print the run and a summary of its load report
def print_run(run, raw_output):
  if raw_output:
    print(run)
    return

  report = run.get('report') or {}
  print(f'Run {run["id"]}: {run["status"]} ({run["run_date"]}, {run["reference_set"]})')
  if run['status'] == 'failed':
    print(f'  Error: {report.get("error")}')
    return
  if run['status'] != 'complete':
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

  groups.required.add_argument('--file', '-f', required = True, metavar = 'string', help = 'The SimPheny run file, comma or tab separated')
  groups.required.add_argument('--reference_set', '-r', required = True, metavar = 'string', help = 'The diagnosed cohort the run matched against')

  groups.optional.add_argument('--run_date', '-d', required = False, default = datetime.date.today().isoformat(), metavar = 'string', help = 'The date of the run, YYYY-MM-DD (default: today)')
  groups.optional.add_argument('--simpheny_version', '-v', required = False, metavar = 'string', help = 'The SimPheny version that produced the run')
  groups.optional.add_argument('--notes', '-n', required = False, metavar = 'string', help = 'Notes on the run')
  groups.optional.add_argument('--covered_query_ids', '-q', required = False, metavar = 'string', help = 'A file of the UDN ids the run covered, one per line or comma separated. Without it only patients in the file count as covered, so a patient with no match cannot be marked as cleared')
  groups.optional.add_argument('--wait', '-w', required = False, action = 'store_true', help = 'Wait for the load to finish and print its report')

  groups.display.add_argument('--raw_output', '-ro', required = False, action = 'store_true', help = 'With --wait, print the full run rather than a summary')

  return parser.parse_args()

if __name__ == "__main__":
  main()
