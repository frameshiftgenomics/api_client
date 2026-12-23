import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# How often to check a collection that is catching up, in seconds
wait_interval = 30

def main():

  # Parse the command line
  args = parse_command_line()

  api_mosaic = init(args)

  try:
    collection = api_mosaic.get_project(args.project_id)
    status = collection.get_variant_sync_status(reference = args.reference)
    while args.wait and status['status'] == 'catching_up':
      print(f'{status["pending_deltas"]} change(s) waiting', file = sys.stderr, flush = True)
      time.sleep(wait_interval)
      status = collection.get_variant_sync_status(reference = args.reference)
  except Exception as e:
    fail('Failed to get the variant sync status. Error was: ' + str(e))

  if args.raw_output:
    print(status)
  else:
    print_status(status)

  # Neither ends without someone acting, or for up to 7 days, so there is nothing to wait for
  if args.wait and status['status'] != 'up_to_date':
    fail(f'The variant sync is {status["status"]}, so the collection will not catch up until it is resumed' + (' or the pause ends' if status['status'] == 'paused' else ''))

# Changes are queued work, each covering up to 10,000 variants, so they are not a number of variants
def print_status(status):
  print(f'Status:          {status["status"]}')
  print(f'Changes waiting: {status["pending_deltas"]}')
  print(f'Last synced:     {status["last_synced_at"] or "never"}')
  if status.get('paused_until'):
    print(f'Paused until:    {status["paused_until"]}')
  if status.get('paused_by'):
    user = status['paused_by']
    print(f'Paused by:       {user["first_name"]} {user["last_name"]} (user {user["id"]})')
  if status.get('stalled_at'):
    print(f'Stalled since:   {status["stalled_at"]}')
  if status.get('last_error'):
    print(f'Last error:      {status["last_error"]}')

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The Mosaic project id of the collection. Any member of the collection can see its status; only a super admin sees who paused it, until when, and the last error')
  groups.optional.add_argument('--reference', '-r', required = False, metavar = 'string', help = 'Only count the changes waiting on this reference, GRCh37 or GRCh38')
  groups.optional.add_argument('--wait', '-w', required = False, action = 'store_true', help = 'Wait until the collection is up to date. Fails if the sync is paused or stalled. After an upload, wait for the upload job to finish first: until then its changes are not counted')
  groups.display.add_argument('--raw_output', '-ro', required = False, action = 'store_true', help = 'Print the full status')

  return parser.parse_args()

if __name__ == "__main__":
  main()
