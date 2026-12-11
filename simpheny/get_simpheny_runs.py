import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init

def main():

  # Parse the command line
  args = parse_command_line()

  api_mosaic = init(args)

  for run in api_mosaic.get_simpheny_runs():
    if args.ids_only:
      print(run['id'])
    else:
      print(f'{run["id"]}: {run["status"]}, {run["run_date"]}, {run["reference_set"]}', f'(SimPheny {run["simpheny_version"]})' if run.get('simpheny_version') else '')

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.display.add_argument('--ids_only', '-io', required = False, action = 'store_true', help = 'Only output the run ids')

  return parser.parse_args()

if __name__ == "__main__":
  main()
