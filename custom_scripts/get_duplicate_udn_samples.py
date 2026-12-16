import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, warning, fail

# The UDN participant id is the first UDN<number> in a sample name, e.g. UDN001459. This is
# case sensitive, to match the Postgres "~" operator
udn_id_pattern = re.compile(r'UDN[0-9]+')

# Find the UDN ids that appear in the names of more than one sample. This is the api equivalent of:
#
#   SELECT count(*) AS duplicated_ids, sum(n) AS sample_rows
#   FROM (
#     SELECT substring(name from 'UDN[0-9]+') AS udn_id, count(*) AS n
#     FROM samples WHERE name ~ 'UDN[0-9]+'
#     GROUP BY 1 HAVING count(*) > 1
#   ) d;
#
# except that only samples in projects the user can see are included. A sample shared by several
# projects is counted once, as it is a single row in the samples table
def main():

  # Parse the command line
  args = parse_command_line()

  api_mosaic = init(args)

  # The -io and -so options are mutually exclusive
  if args.ids_only and args.summary_only:
    fail('Only one of --ids_only or --summary_only can be specified at a time')

  # Get the projects to check. Collections are skipped, as their samples all belong to projects
  if args.project_ids:
    project_ids = args.project_ids.split(',') if ',' in args.project_ids else [args.project_ids]
  else:
    try:
      project_ids = [project['id'] for project in api_mosaic.get_projects() if not project.get('is_collection')]
    except Exception as e:
      fail('Failed to get the Mosaic projects. Error was: ' + str(e))

  # Remove any projects to be ignored. A sample in an ignored project is still included if it
  # also belongs to a project that is checked
  if args.ignore_project_ids:
    ignore_project_ids = set(project_id.strip() for project_id in args.ignore_project_ids.split(','))
    project_ids = [project_id for project_id in project_ids if str(project_id).strip() not in ignore_project_ids]

  # Get the samples in each project, keyed on the sample id so shared samples are only counted once
  samples = {}
  for project_id in project_ids:
    project = api_mosaic.get_project(project_id)
    try:
      project_samples = project.get_samples(include_restricted = True)
    except Exception as e:
      warning('Failed to get the samples for project ' + str(project_id) + '. Error was: ' + str(e))
      continue

    for sample in project_samples:
      if sample['id'] not in samples:
        samples[sample['id']] = {'name': sample['name'], 'projects': []}
      samples[sample['id']]['projects'].append({'id': project.id, 'name': project.name})

  # Group the samples by the UDN id in their name
  udn_samples = {}
  for sample_id in samples:
    match = udn_id_pattern.search(samples[sample_id]['name'] or '')
    if match:
      if match.group(0) not in udn_samples:
        udn_samples[match.group(0)] = []
      udn_samples[match.group(0)].append(sample_id)

  # If a single UDN id was requested, show its samples, however many there are
  if args.udn_id:
    duplicates = {args.udn_id: udn_samples.get(args.udn_id, [])}
  else:
    duplicates = {udn_id: sample_ids for udn_id, sample_ids in udn_samples.items() if len(sample_ids) > 1}

  # If only output samples ids is set, provide the limited output: the UDN id found in more than one
  # sample name, the id of each sample it was found in, and the ids of the projects holding that sample
  if args.ids_only:
    for udn_id in sorted(duplicates):
      for sample_id in sorted(duplicates[udn_id]):
        project_ids = ','.join(str(project['id']) for project in samples[sample_id]['projects'])
        print(udn_id, ':', sample_id, ':', project_ids, sep = '')
    return

  if not args.udn_id:
    print('duplicated_ids: ', len(duplicates), sep = '')
    print('sample_rows: ', sum(len(sample_ids) for sample_ids in duplicates.values()), sep = '')
    if args.summary_only:
      return

  # Output each UDN id with the name, id and projects (name:id) of its samples
  for udn_id in sorted(duplicates):
    print(udn_id, ': ', len(duplicates[udn_id]), ' samples', sep = '')
    for sample_id in sorted(duplicates[udn_id]):
      projects = ', '.join(project['name'] + ':' + str(project['id']) for project in samples[sample_id]['projects'])
      print('  ', samples[sample_id]['name'], ':', sample_id, ' (', projects, ')', sep = '')

# Input options
def parse_command_line():
  parser, groups = base_parser()
  project_arguments = groups.project
  optional_arguments = groups.optional
  display_arguments = groups.display

  # Limit the check to specific projects
  project_arguments.add_argument('--project_ids', '-p', required = False, metavar = 'string', help = 'A comma separated list of project ids to check. Default: all projects the user can see')
  project_arguments.add_argument('--ignore_project_ids', '-i', required = False, metavar = 'string', help = 'A comma separated list of project ids to skip')

  # Show the samples for a single UDN id
  optional_arguments.add_argument('--udn_id', '-u', required = False, metavar = 'string', help = 'Only show the samples whose name contains this UDN id, e.g. UDN001459')

  # Output options
  display_arguments.add_argument('--ids_only', '-io', required = False, action = 'store_true', help = 'Only output the duplicated UDN id, sample id and project ids, as UDN id:sample id:project ids')
  display_arguments.add_argument('--summary_only', '-so', required = False, action = 'store_true', help = 'Only output the duplicated id and sample counts')

  return parser.parse_args()

if __name__ == "__main__":
  main()
