import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, warning, fail

# Upload the MANE protein effects of variants (the protein_effects.tsv Calypso writes). These are not annotations: Mosaic
# has an endpoint and a table for them, and uses them to find variants with the same effect on a protein as a ClinVar
# pathogenic variant. The effects belong to the variants, so they apply in every project with those variants, whichever
# GRCh38 project they are uploaded to. The variants must already be in Mosaic: any that are not are skipped
def main():

  # Parse the command line
  args = parse_command_line()
  if not os.path.isfile(args.tsv):
    fail('The tsv file does not exist: ' + str(args.tsv))

  api_mosaic = init(args)

  # Opening the project fetches it, so a wrong project id or token fails here, and a 404 from the upload can only mean
  # that this Mosaic does not have the endpoint
  try:
    project = api_mosaic.get_project(args.project_id)
  except Exception as e:
    fail('Failed to open project ' + str(args.project_id) + '. Error was: ' + str(e))

  try:
    data = project.post_protein_effects_file(args.tsv, clinvar_version = args.clinvar_version, disable_successful_notification = args.disable_successful_notification, use_new_vep_version = args.use_new_vep_version)
  except Exception as e:
    if 'HTTP 404' in str(e):
      warning('The protein effects were not uploaded: this version of Mosaic does not support them')
      return
    fail('Failed to upload the protein effects (the token must belong to a super admin). Error was: ' + str(e))
  print(data['message'], ' Protein effects upload job id: ', data['redis_job_id'], ', file: ', args.tsv, sep = '')

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The id of a GRCh38 Mosaic project')
  groups.required.add_argument('--tsv', '-t', required = True, metavar = 'string', help = 'The protein effects tsv file to upload')
  groups.optional.add_argument('--clinvar_version', '-v', required = False, metavar = 'string', help = "The ClinVar release (YYYYMMDD), only if the tsv holds all of that release's own coding pathogenic and likely pathogenic variants. Mosaic then says when a variant has no match in it")
  groups.optional.add_argument('--use_new_vep_version', '-w', required = False, action = 'store_true', help = 'Accept a tsv from a newer VEP version than Mosaic uses. All protein effects from the older version stop being compared, in every project, until they are uploaded again')
  groups.optional.add_argument('--disable_successful_notification', '-n', required = False, action = 'store_true', help = 'Only send a notification if the upload fails')

  return parser.parse_args()

if __name__ == "__main__":
  main()
