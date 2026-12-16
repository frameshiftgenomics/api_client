import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

def main():

  # Parse the command line
  args = parse_command_line()
  if len(args.fingerprint) != 40:
    fail('--fingerprint must be the 40 character fingerprint from get_slow_queries.py')

  api_mosaic = init(args)

  occurrences = []
  for occurrence in api_mosaic.get_telemetry_slow_query_occurrences(args.fingerprint):
    if args.failed_only and not occurrence.get('failed'):
      continue
    occurrences.append(occurrence)
    if args.top and len(occurrences) >= args.top:
      break

  if args.raw_output:
    print(json.dumps(occurrences, indent = 2, default = str))
    return

  print(len(occurrences), 'occurrences', file = sys.stderr)
  for occurrence in occurrences:
    failed = 'FAILED' if occurrence.get('failed') else 'ok'
    issued_by = f'{occurrence.get("method") or ""} {occurrence.get("route_template") or "(no request: a job or worker)"}'.strip()
    user = ' '.join(filter(None, [occurrence.get('user_first_name'), occurrence.get('user_last_name')]))
    print(f'{occurrence["id"]}  {occurrence["occurred_at"]}  {occurrence["duration_ms"]} ms  {failed}  {issued_by}', f'({user})' if user else '')

    # The statement as it ran, with its bindings, for a manual EXPLAIN
    if args.show_statement:
      print(occurrence.get('sql'))
      print('bindings:', json.dumps(occurrence.get('bindings'), default = str))
      print()

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.required.add_argument('--fingerprint', '-f', required = True, metavar = 'string', help = 'The statement shape, from get_slow_queries.py')

  groups.optional.add_argument('--failed_only', '-fo', required = False, action = 'store_true', help = 'Only the occurrences that failed (timeouts among them)')
  groups.optional.add_argument('--top', '-t', required = False, type = int, metavar = 'integer', help = 'Only the newest N occurrences')

  groups.display.add_argument('--show_statement', '-ss', required = False, action = 'store_true', help = 'Print each statement with its bindings')
  groups.display.add_argument('--raw_output', '-ro', required = False, action = 'store_true', help = 'Output the occurrences as JSON')

  return parser.parse_args()

if __name__ == "__main__":
  main()
