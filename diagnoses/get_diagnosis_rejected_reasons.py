import csv
import os
import sys

from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init

# Get the rejected_reason of every diagnosis on the instance. Diagnoses live under samples, so this
# walks every project the token can see, every sample in each project, and every diagnosis on each
# sample. Collections are skipped: their samples belong to member projects, which are visited anyway.
#
# The samples and diagnoses are requested from several threads at once (--threads). Rate limited
# requests are retried by the api client, so raising the thread count past what the server allows
# only adds waiting.
#
# Only diagnoses that are currently rejected carry a reason; reopening a diagnosis clears it.

columns = ['project_id', 'project_name', 'sample_id', 'sample_name', 'diagnosis_id', 'diagnosis_name', 'review_status', 'rejected_at', 'rejected_reason']

def main():

  # Parse the command line
  args = parse_command_line()
  api_mosaic = init(args)

  # Get the projects to check, leaving out collections
  projects = [project for project in api_mosaic.get_projects(project_ids = args.project_ids) if not project.get('is_collection')]
  print('Checking ', len(projects), ' projects with ', args.threads, ' threads', sep = '', file = sys.stderr)

  with ThreadPoolExecutor(args.threads) as executor:

    # Get the samples in every project
    samples = []
    for project, project_samples in zip(projects, executor.map(lambda project: get_samples(api_mosaic, project), projects)):
      samples.extend((project, sample) for sample in project_samples)
    print('Checking ', len(samples), ' samples', sep = '', file = sys.stderr)

    # Get the diagnoses on every sample, writing them out in project and sample order as they arrive
    writer = csv.DictWriter(sys.stdout, fieldnames = columns, delimiter = '\t', extrasaction = 'ignore')
    writer.writeheader()

    total = 0
    rejected = 0
    results = executor.map(lambda pair: get_diagnoses(api_mosaic, *pair), samples)
    for count, ((project, sample), diagnoses) in enumerate(zip(samples, results), 1):
      for diagnosis in diagnoses:
        total += 1
        if diagnosis.get('rejected_reason'):
          rejected += 1
        elif not args.all:
          continue

        writer.writerow({
          'project_id': project['id'],
          'project_name': project['name'],
          'sample_id': sample['id'],
          'sample_name': sample['name'],
          'diagnosis_id': diagnosis['id'],
          'diagnosis_name': diagnosis.get('name'),
          'review_status': diagnosis.get('review_status'),
          'rejected_at': diagnosis.get('rejected_at'),
          'rejected_reason': diagnosis.get('rejected_reason')
        })

      if count % 500 == 0 or count == len(samples):
        print('  ', count, ' of ', len(samples), ' samples', sep = '', file = sys.stderr)

  print('Found ', total, ' diagnoses, ', rejected, ' with a rejected_reason', sep = '', file = sys.stderr)

# Get the samples in a project. A project that cannot be read is reported and treated as empty
def get_samples(api_mosaic, project):
  try:
    return api_mosaic.get(f'projects/{project["id"]}/samples')
  except Exception as e:
    print(f'WARNING: Failed to get the samples for project {project["id"]}. Error was: {e}', file = sys.stderr)
    return []

# Get every diagnosis on a sample, walking all the pages. A sample that cannot be read is reported
# and treated as having no diagnoses
def get_diagnoses(api_mosaic, project, sample):
  try:
    return list(api_mosaic.get_paged_route_iter(f'projects/{project["id"]}/samples/{sample["id"]}/diagnoses', params = {'limit': 100}))
  except Exception as e:
    print(f'WARNING: Failed to get the diagnoses for project {project["id"]}, sample {sample["id"]}. Error was: {e}', file = sys.stderr)
    return []

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_ids', '-p', required = False, nargs = '+', type = int, metavar = 'integer', help = 'Only check these project ids (default: every project the token can see)')
  groups.optional.add_argument('--threads', '-t', required = False, type = int, default = 8, metavar = 'integer', help = 'The number of requests to make at once (default: 8)')
  groups.display.add_argument('--all', '-al', required = False, action = 'store_true', help = 'Output every diagnosis, not only those with a rejected_reason')

  return parser.parse_args()

if __name__ == "__main__":
  main()
