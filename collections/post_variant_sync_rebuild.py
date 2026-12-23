import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

def main():

  # Parse the command line
  args = parse_command_line()

  api_mosaic = init(args)

  try:
    status = api_mosaic.get_project(args.project_id).post_variant_sync_rebuild()
  except Exception as e:
    fail('Failed to request the rebuild. Error was: ' + str(e))

  print(f'Rebuild requested. Status: {status["status"]}')
  if status.get('message'):
    print(status['message'])

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = "The Mosaic project id of the collection to rebuild from its projects, as a repair. Runs in the background, and waits if the sync is paused. Super admins only")

  return parser.parse_args()

if __name__ == "__main__":
  main()
