import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

def main():

  # Parse the command line
  args = parse_command_line()

  api_mosaic = init(args)

  try:
    status = api_mosaic.get_project(args.project_id).post_variant_sync_resume()
  except Exception as e:
    fail('Failed to resume the variant sync. Error was: ' + str(e))

  print(f'Variant sync resumed. Status: {status["status"]}, with {status["pending_deltas"]} change(s) waiting')

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The Mosaic project id of the collection to resume. Ends a pause (whoever started it), a stall or both. Super admins only')

  return parser.parse_args()

if __name__ == "__main__":
  main()
