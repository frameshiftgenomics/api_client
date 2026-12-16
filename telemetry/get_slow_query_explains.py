import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# Reads the plans already kept for a shape: nothing is run on the database. A new EXPLAIN ANALYZE
# re-runs the statement on the live database, so it is deliberately not offered here

def main():

  # Parse the command line
  args = parse_command_line()
  if len(args.fingerprint) != 40:
    fail('--fingerprint must be the 40 character fingerprint from get_slow_queries.py')

  api_mosaic = init(args)

  explains = list(api_mosaic.get_telemetry_slow_query_explains(args.fingerprint))
  if args.raw_output:
    print(json.dumps(explains, indent = 2, default = str))
    return

  if not explains:
    print('No plans have been kept for this shape', file = sys.stderr)
  for explain in explains:
    kind = 'EXPLAIN ANALYZE' if explain.get('analyzed') else 'EXPLAIN'
    print(f'=== {explain["id"]}  {explain["created_at"]}  {kind} ({explain.get("mode")}), {explain.get("duration_ms")} ms, occurrence {explain.get("occurrence_id")}')
    if explain.get('reason'):
      print('reason:', explain['reason'])
    if explain.get('error'):
      print('error:', explain['error'])
    if explain.get('plan'):
      print(explain['plan'])
    print()

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.required.add_argument('--fingerprint', '-f', required = True, metavar = 'string', help = 'The statement shape, from get_slow_queries.py')

  groups.display.add_argument('--raw_output', '-ro', required = False, action = 'store_true', help = 'Output the plans as JSON')

  return parser.parse_args()

if __name__ == "__main__":
  main()
