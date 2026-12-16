import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

allowed_surfaces = ['internal', 'external', 'cli']
allowed_reasons = ['slow', 'server_error']

# The variant list's statement timeout (helpers/queries.js SQL_TIMEOUT). A request this slow almost
# certainly hit it: the list answers 422 ("The filter is taking too long"), the count 200 with
# query_status timeout
statement_timeout_ms = 7000

# The variant query parameters that narrow it, by what they are
# (chr/start/end is the region filter; the HPO and diagnosis filters resolve to genes)
location_params = ['genes', 'gene_sets', 'chr', 'variant_set_id', 'variant_ids', 'hpo_terms', 'hpo_sync', 'diagnosis_sync', 'include_proband_hpo_terms']
genotype_params = ['alt_samples', 'hom_samples', 'het_samples', 'ref_samples', 'nocall_samples', 'ref_nocall_het_samples', 'collection_ids', 'sample_attributes', 'relation_genotypes']
other_params = ['var_type', 'variant_length_min', 'variant_length_max', 'compound_het_strict', 'compound_het_inclusive']

def main():

  # Parse the command line
  args = parse_command_line()
  if args.surface and args.surface not in allowed_surfaces:
    fail('--surface must be one of: ' + ', '.join(allowed_surfaces))
  if args.reason and args.reason not in allowed_reasons:
    fail('--reason must be one of: ' + ', '.join(allowed_reasons))

  api_mosaic = init(args)

  samples = []
  for sample in api_mosaic.get_telemetry_request_samples(endpoint = args.endpoint, surface = args.surface, reason = args.reason):
    if args.since and str(sample.get('occurred_at', '')) < args.since:
      break
    if args.timeouts_only and not timed_out(sample):
      continue
    samples.append(sample)
    if args.top and len(samples) >= args.top:
      break

  if args.raw_output:
    print(json.dumps(samples, indent = 2, default = str))
    return

  print(len(samples), 'requests', file = sys.stderr)

  # One line per filter combination: how often it was slow, how often it timed out, and how slow
  if args.summarise:
    groups = collections.defaultdict(list)
    for sample in samples:
      groups[filter_signature(query_of(sample))].append(sample)
    ordered = sorted(groups.items(), key = lambda item: sum(s['duration_ms'] for s in item[1]), reverse = True)
    for signature, members in ordered:
      durations = sorted(s['duration_ms'] for s in members)
      timeouts = sum(1 for s in members if timed_out(s))
      projects = sorted({project_of(s) for s in members if project_of(s)})
      print(f'{len(members)} requests, {timeouts} timed out, median {durations[len(durations) // 2]} ms, max {durations[-1]} ms, projects {",".join(projects)}')
      print('  ', signature)
    return

  for sample in samples:
    flag = 'TIMEOUT' if timed_out(sample) else ''
    print(f'{sample["occurred_at"]}  {sample["duration_ms"]} ms  {sample.get("status")}  {sample.get("method")} {sample.get("path")}  {flag}')
    print('  ', filter_signature(query_of(sample)))

def timed_out(sample):
  return sample.get('status') == 422 or (sample.get('duration_ms') or 0) >= statement_timeout_ms

def query_of(sample):
  request = sample.get('request') or {}
  if request.get('truncated'):
    return { '_truncated': request.get('reason') }
  return request.get('query') or {}

def project_of(sample):
  parts = (sample.get('path') or '').split('/')
  return parts[parts.index('projects') + 1] if 'projects' in parts and parts.index('projects') + 1 < len(parts) else None

# A list from the query string: qs gives a list, or an object keyed by index past 20 entries
def as_list(value):
  if isinstance(value, dict):
    return [value[key] for key in sorted(value, key = lambda key: int(key) if str(key).isdigit() else 0)]
  if isinstance(value, list):
    return value
  return [] if value in (None, '') else [value]

def is_true(value):
  return value is True or value == 'true'

# What a request filtered on, without its values: each annotation filter by uid and kind, then which
# location, genotype and other filters it carried, and how it was sorted
def filter_signature(query):
  if '_truncated' in query:
    return f'(query not stored: {query["_truncated"]})'

  parts = []
  for annotation_filter in as_list(query.get('annotation_filters')):
    if not isinstance(annotation_filter, dict):
      continue
    values = as_list(annotation_filter.get('values'))
    if is_true(annotation_filter.get('has_value')):
      kind = 'no value' if is_true(annotation_filter.get('exclude')) else 'any value'
    elif values:
      kind = ('none of ' if is_true(annotation_filter.get('exclude')) else 'any of ') + '|'.join(str(value) for value in values)
    else:
      bounds = []
      if annotation_filter.get('min') not in (None, ''):
        bounds.append(f'>= {annotation_filter["min"]}')
      if annotation_filter.get('max') not in (None, ''):
        bounds.append(f'<= {annotation_filter["max"]}')
      kind = ' and '.join(bounds) or 'no condition'
    parts.append(f'{annotation_filter.get("uid", "?")} {kind}')

  located = [param for param in location_params if as_list(query.get(param)) and query.get(param) not in ('false', False)]
  genotypes = [param for param in genotype_params if as_list(query.get(param))]
  others = [param for param in other_params if query.get(param) not in (None, '', 'false', False)]
  parts.append('location: ' + (','.join(located) if located else 'NONE'))
  if genotypes:
    parts.append('genotypes: ' + ','.join(genotypes))
  if others:
    parts.append(','.join(others))
  if query.get('order_by'):
    parts.append(f'sort: {query["order_by"]} {query.get("order_dir", "")}'.strip())

  return '; '.join(parts)

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.optional.add_argument('--endpoint', '-e', required = False, default = '/projects/:project_id/variants', metavar = 'string', help = 'The route template (default /projects/:project_id/variants; the count is /projects/:project_id/variants/count)')
  groups.optional.add_argument('--surface', '-su', required = False, metavar = 'string', help = 'Only this surface: ' + ', '.join(allowed_surfaces) + ' (the web app is internal)')
  groups.optional.add_argument('--reason', '-r', required = False, default = 'slow', metavar = 'string', help = 'Why the request was kept: ' + ', '.join(allowed_reasons) + ' (default slow)')
  groups.optional.add_argument('--since', '-si', required = False, metavar = 'string', help = 'Stop at requests older than this date (ISO 8601)')
  groups.optional.add_argument('--timeouts_only', '-to', required = False, action = 'store_true', help = 'Only requests that hit the statement timeout')
  groups.optional.add_argument('--top', '-t', required = False, type = int, metavar = 'integer', help = 'Only the newest N requests after filtering')

  groups.display.add_argument('--summarise', '-s', required = False, action = 'store_true', help = 'One line per filter combination, the most time first')
  groups.display.add_argument('--raw_output', '-ro', required = False, action = 'store_true', help = 'Output the requests as JSON (their filter values included)')

  return parser.parse_args()

if __name__ == "__main__":
  main()
