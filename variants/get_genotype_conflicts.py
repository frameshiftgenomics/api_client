import os
import sys
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# List a project's genotype conflicts (Mosaic #7621): variants where a sample is recorded as more than
# one of hom, het and missing, as JSON. With --count_only, just the counts.
def main():

  # Parse the command line
  args = parse_command_line()

  api_mosaic = init(args)

  # Open an api client project object for the defined project
  try:
    project = api_mosaic.get_project(args.project_id)
  except Exception as e:
    fail('failed to open project. Error was: ' + str(e))

  try:
    if args.count_only:
      result = project.get_genotype_conflict_counts(ignore_haploid = args.ignore_haploid)
    else:
      result = list(project.get_genotype_conflicts(ignore_haploid = args.ignore_haploid))
  except Exception as e:
    fail('failed to get genotype conflicts. Error was: ' + str(e))

  print(json.dumps(result, indent = 2))

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The Mosaic project id')
  groups.optional.add_argument('--count_only', '-co', required = False, action = 'store_true', help = 'Print only the counts')
  groups.optional.add_argument('--ignore_haploid', '-ih', required = False, action = 'store_true', help = "Leave out haploid conflicts (a Male's chrX/chrY hom and het outside the PARs)")

  return parser.parse_args()

if __name__ == "__main__":
  main()
