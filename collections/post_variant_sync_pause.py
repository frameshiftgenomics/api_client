import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# The longest pause Mosaic allows: 7 days
max_hours = 168

def main():

  # Parse the command line
  args = parse_command_line()
  if args.hours is not None and not 1 <= args.hours <= max_hours:
    fail(f'--hours must be from 1 to {max_hours}')

  api_mosaic = init(args)

  # Opening the project fetches it, so a wrong project id or token fails here, and a 404 from the pause can only mean
  # that this Mosaic does not have the endpoint
  try:
    collection = api_mosaic.get_project(args.project_id)
  except Exception as e:
    fail('Failed to open project ' + str(args.project_id) + '. Error was: ' + str(e))

  try:
    status = collection.post_variant_sync_pause(hours = args.hours)
  except Exception as e:
    if 'HTTP 404' in str(e):
      fail('The variant sync was not paused: this version of Mosaic does not support it')
    fail('Failed to pause the variant sync. Error was: ' + str(e))

  print(f'Variant sync paused until {status["paused_until"]}, with {status["pending_deltas"]} change(s) waiting')

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The Mosaic project id of the collection to pause. Super admins only')
  groups.optional.add_argument('--hours', '-o', required = False, type = int, metavar = 'integer', help = 'How long to pause for, 1 to 168 hours (default: 24). Changes keep queuing, and are applied when the pause ends or the sync is resumed. Pausing again can extend the pause, but never shortens it')

  return parser.parse_args()

if __name__ == "__main__":
  main()
