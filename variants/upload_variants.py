import json
import os
import sys
import time
from pprint import pprint

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# The genotype modes Mosaic accepts: 'merge' adds the file's carriers to a variant's stored ones, 'replace' makes the
# file authoritative for the genotypes of the samples it maps, on the variants it holds
allowed_genotype_modes = ['merge', 'replace']

def main():

  # Parse the command line
  args = parse_command_line()
  if args.genotype_mode and args.genotype_mode not in allowed_genotype_modes:
    fail('--genotype_mode must be one of: ' + ', '.join(allowed_genotype_modes))
  replacing = args.genotype_mode == 'replace'
  if not replacing and (args.preview or args.delete_uncarried or args.remove_contradicted):
    fail('--preview, --delete_uncarried and --remove_contradicted can only be used with --genotype_mode replace')

  api_mosaic = init(args)

  # Open an api client project object for the defined project
  project = api_mosaic.get_project(args.project_id)

  # Check the vcf files
  has_vcfs = False
  for sample in project.get_samples():
    for sample_file in project.get_sample_files(sample['id']):
      if sample_file['type'] == 'vcf':
        if not sample_file['vcf_sample_name']:
          fail('Vcf file attached to the project does not have the vcf_sample_field set. This is required for the upload to complete')
        has_vcfs = True
        break
  if not has_vcfs and not args.sample_map:
    fail('project has no associated vcf files and so a sample map (--sample_map, -s) is required')

  # Set the sample map and notifications
  sample_map = args.sample_map if args.sample_map else None
  notifications = 'false' if args.enable_notifications else 'true'

  # Upload the variants
  try:
    data = project.post_variant_file(args.vcf, upload_type = args.method, disable_successful_notification = notifications, sample_map=sample_map,
                                     genotype_mode = args.genotype_mode, preview = args.preview, delete_uncarried = args.delete_uncarried,
                                     remove_contradicted = args.remove_contradicted)
  except Exception as e:
    fail('Failed to upload variants. Error: ' + str(e))

  # A replace upload reports what it did (or, for a preview, would do) in the job's result, so wait for the job and
  # print its genotype report as JSON
  if replacing:
    print(json.dumps(wait_for_genotype_report(api_mosaic, data['redis_job_id'], args.poll_interval), indent = 2))

# Poll the job until it completes, returning its genotype report, or fail if the job fails
def wait_for_genotype_report(api_mosaic, job_id, poll_interval):
  while True:
    try:
      job = api_mosaic.get_job_status(job_id)
    except Exception as e:
      fail('Failed to get the status of job ' + str(job_id) + '. Error: ' + str(e))
    status = job.get('status')
    if status == 'completed':
      if 'genotype_report' not in job:
        fail('Job ' + str(job_id) + ' completed without a genotype report')
      return job['genotype_report']
    if status == 'failed':
      fail('Job ' + str(job_id) + ' failed')
    time.sleep(poll_interval)

# Input options
def parse_command_line():
  parser, groups = base_parser()
  project_arguments = groups.project
  required_arguments = groups.required
  optional_arguments = groups.optional

  # The project id to which the filter is to be added is required
  project_arguments.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The Mosaic project id to add variant filters to')

  # Additional arguments
  required_arguments.add_argument('--method', '-m', required = True, metavar = 'string', help = 'The variant upload method: "allele, no-validation, position, raw, sv-no-validation"')
  required_arguments.add_argument('--vcf', '-v', required = True, metavar = 'string', help = 'The vcf file to upload variants from')
  optional_arguments.add_argument('--enable_notifications', '-e', required = False, action = 'store_true', help = 'If set, notifications will be provided. Otherwise, notifications will only be provided for failures')

  # If there is no vcf file attached to the project, we need a file connecting the sample ids to the vcf sample names
  optional_arguments.add_argument('--sample_map', '-s', required = False, metavar = 'string', help = 'The sample map file which is required if there are no vcf files attached to the project')

  # Replacing genotypes rather than merging them
  optional_arguments.add_argument('--genotype_mode', '-g', required = False, metavar = 'string', help = 'How the genotypes meet those already in the project: "merge" (the default) or "replace". With "replace" the script waits for the job and prints its genotype report as JSON')
  optional_arguments.add_argument('--preview', '-pv', required = False, action = 'store_true', help = 'With --genotype_mode replace: change nothing, and report what the upload would do')
  optional_arguments.add_argument('--delete_uncarried', '-du', required = False, action = 'store_true', help = 'With --genotype_mode replace: remove variants left with no carrier and nothing attached from the project')
  optional_arguments.add_argument('--remove_contradicted', '-rc', required = False, action = 'store_true', help = 'With --genotype_mode replace: delete the contradicted inheritance and compound het records whose own sample\'s call changed and no diagnosis uses. Records contradicted only by another sample\'s change are reported, and kept')
  optional_arguments.add_argument('--poll_interval', '-pi', required = False, type = int, default = 10, metavar = 'integer', help = 'Seconds between checks on a replace upload\'s job (default 10)')

  return parser.parse_args()

if __name__ == "__main__":
  main()
