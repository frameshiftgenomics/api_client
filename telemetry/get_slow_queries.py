import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# The server's own orders, and 'total' (count x mean), which is worked out here: the shape that costs
# the most time overall is rarely the single slowest one
allowed_sorts = ['max', 'mean', 'count', 'last_seen', 'total']

# What a variant query reads: the variants table joined to a project's (p<id>) or a collection's
# genotype table
variant_query_markers = ['from variants v', 'projects.p']

def main():

  # Parse the command line
  args = parse_command_line()
  if args.sort not in allowed_sorts:
    fail('--sort must be one of: ' + ', '.join(allowed_sorts))

  api_mosaic = init(args)

  server_sort = None if args.sort == 'total' else args.sort
  shapes = []
  for shape in api_mosaic.get_telemetry_slow_queries(start_date = args.start_date, end_date = args.end_date, sort = server_sort):
    sql = shape.get('sql') or ''
    if args.failed_only and not shape.get('ever_failed'):
      continue
    if args.variant_queries and not all(marker in sql for marker in variant_query_markers):
      continue
    if args.contains and args.contains not in sql:
      continue
    shape['total_ms'] = (shape.get('mean_duration_ms') or 0) * (shape.get('occurrence_count') or 0)
    shapes.append(shape)

  if args.sort == 'total':
    shapes.sort(key = lambda shape: shape['total_ms'], reverse = True)
  if args.top:
    shapes = shapes[:args.top]

  if args.raw_output:
    print(json.dumps(shapes, indent = 2, default = str))
    return

  print(len(shapes), 'statement shapes', file = sys.stderr)
  for shape in shapes:
    if args.ids_only:
      print(shape['fingerprint'])
      continue

    # A failure past the page's 7 s statement timeout is almost certainly the timeout itself
    failed = 'FAILED' if shape.get('ever_failed') else 'ok'
    print(f'{shape["fingerprint"]}  count {shape["occurrence_count"]} (stored {shape.get("stored_occurrence_count")}), '
          f'max {shape["max_duration_ms"]} ms, mean {shape["mean_duration_ms"]} ms, total {round(shape["total_ms"] / 1000)} s, '
          f'{failed}, last seen {shape["last_seen_at"]}, plans kept {shape.get("explain_count", 0)}')
    sql = ' '.join((shape.get('sql') or '').split())
    print('  ', sql if args.full_sql else sql[:args.sql_chars] + ('...' if len(sql) > args.sql_chars else ''))
    print()

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.optional.add_argument('--start_date', '-sd', required = False, metavar = 'string', help = 'Only shapes last seen on or after this date (ISO 8601, e.g. 2026-11-15)')
  groups.optional.add_argument('--end_date', '-ed', required = False, metavar = 'string', help = 'Only shapes last seen before this date (ISO 8601)')
  groups.optional.add_argument('--sort', '-s', required = False, default = 'total', metavar = 'string', help = 'Order, descending: ' + ', '.join(allowed_sorts) + ' (default total: count x mean)')
  groups.optional.add_argument('--failed_only', '-fo', required = False, action = 'store_true', help = 'Only shapes that have ever failed (timeouts among them)')
  groups.optional.add_argument('--variant_queries', '-vq', required = False, action = 'store_true', help = 'Only variant queries (the variants table joined to a genotype table)')
  groups.optional.add_argument('--contains', '-ct', required = False, metavar = 'string', help = 'Only shapes whose statement contains this text (e.g. a14_string_values)')
  groups.optional.add_argument('--top', '-t', required = False, type = int, metavar = 'integer', help = 'Only the first N shapes after filtering')

  groups.display.add_argument('--full_sql', '-fs', required = False, action = 'store_true', help = 'Print each statement in full (as stored: capped at 8000 characters)')
  groups.display.add_argument('--sql_chars', '-sc', required = False, type = int, default = 300, metavar = 'integer', help = 'Characters of each statement to print without --full_sql (default 300)')
  groups.display.add_argument('--ids_only', '-io', required = False, action = 'store_true', help = 'Only output the fingerprints')
  groups.display.add_argument('--raw_output', '-ro', required = False, action = 'store_true', help = 'Output the shapes as JSON')

  return parser.parse_args()

if __name__ == "__main__":
  main()
