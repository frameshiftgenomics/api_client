import os
import sys
import time

from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, warning, fail

# Upload variant annotations from many tsv files, only submitting a new upload when the number of the
# user's jobs still waiting or running in the Mosaic queue is below a threshold. Each upload copies its
# tsv into Mosaic's temp space until the job finishes, so queueing thousands at once fills it up.
#
# The input file is tab separated, one upload per line:
#
#   tsv_path [<TAB> project_id]
#
# The project id is only needed for private or custom annotations. If it is omitted, the project is
# determined from the annotation uids in the tsv header, which must all originate in the same GRCh37 or
# GRCh38 annotation project (as for upload_annotations.py). If it is given, every annotation uid in the
# header that is not a global annotation must exist (with its version, if given as uid@version) in that
# project. All files are checked before anything is submitted.
#
# Blank lines and lines starting with '#' are ignored. Each upload is recorded in the log file as it is
# submitted, and uploads already recorded as submitted are skipped, so an interrupted run can simply be
# restarted with the same arguments. Uploads that failed to submit are retried on a rerun.

# The job statuses for which the uploaded file is still held in temp space
pending_statuses = ['waiting', 'active', 'delayed']

# The jobs route returns at most this many jobs per status (the range per_status_start - per_status_end is
# capped at 200, inclusive)
max_jobs_per_status = 201

# The first 5 columns of an annotation tsv are coordinate information, the rest are annotation uids
n_coordinate_columns = 5

def main():

  # Parse the command line
  args = parse_command_line()

  # Check the inputs before starting, so a bad line does not stop a run part way through
  if args.max_jobs < 1 or args.max_jobs >= max_jobs_per_status:
    fail('--max_jobs must be between 1 and ' + str(max_jobs_per_status - 1))
  if args.wait < 1:
    fail('--wait must be at least 1 second')
  uploads = read_uploads(args.input)

  # Skip the uploads that a previous run already submitted. Uploads with an explicit project id are
  # matched on (tsv, project id); uploads whose project is determined from the tsv are matched on the tsv
  submitted = read_submitted(args.log)
  submitted_tsvs = {tsv for tsv, _ in submitted}
  to_upload = []
  for upload in uploads:
    if upload['project_id']:
      if (upload['tsv'], upload['project_id']) not in submitted:
        to_upload.append(upload)
    elif upload['tsv'] not in submitted_tsvs:
      to_upload.append(upload)
  print('Uploads in input: ', len(uploads), ', already submitted: ', len(uploads) - len(to_upload), ', to submit: ', len(to_upload), sep = '')
  if not to_upload:
    return

  api_mosaic = init(args)
  allow_deletion = 'true' if args.allow_deletion else 'false'
  notifications = 'false' if args.enable_notifications else 'true'

  # Work out and check the project for every upload before submitting any
  resolve_projects(api_mosaic, to_upload)

  # Project objects are cached, since many tsv files are likely to go to the same project
  projects = {}
  n_submitted = 0
  n_failed = 0
  with open(args.log, 'a') as log:
    for i, upload in enumerate(to_upload, start = 1):

      # Wait until there is room in the queue
      wait_for_queue(api_mosaic, args.max_jobs, args.wait)

      prefix = '[' + str(i) + '/' + str(len(to_upload)) + '] '
      try:
        if upload['upload_project_id'] not in projects:
          projects[upload['upload_project_id']] = api_mosaic.get_project(upload['upload_project_id'])
        project = projects[upload['upload_project_id']]
        data = project.post_annotation_file(upload['tsv'], allow_deletion = allow_deletion, disable_successful_notification = notifications)
        job_id = data['redis_job_id'] if data and 'redis_job_id' in data else ''
        write_log(log, upload, 'submitted', job_id)
        print(prefix, 'Submitted ', upload['tsv'], ' to project ', upload['upload_project_id'], ', job: ', job_id, sep = '')
        n_submitted += 1
      except Exception as e:
        error = ' '.join(str(e).split())
        write_log(log, upload, 'failed', error)
        warning(prefix + 'Failed to submit ' + upload['tsv'] + ' to project ' + upload['upload_project_id'] + ': ' + error)
        n_failed += 1

  print('Finished. Submitted: ', n_submitted, ', failed to submit: ', n_failed, ', log: ', args.log, sep = '')
  if n_failed > 0:
    print('Rerun with the same arguments to retry the failed uploads')

# Input options
def parse_command_line():
  parser, groups = base_parser()
  required_arguments = groups.required
  optional_arguments = groups.optional

  required_arguments.add_argument('--input', '-i', required = True, metavar = 'string', help = 'Tab separated file of uploads: tsv path and, optionally, the project id to upload to')
  optional_arguments.add_argument('--allow_deletion', '-d', required = False, action = 'store_true', help = 'If a tsv file contains a blank annotation, overwrite the existing value in the database with null. Default: false')
  optional_arguments.add_argument('--max_jobs', '-j', required = False, type = int, default = 5, metavar = 'integer', help = 'Only submit an upload when fewer than this many of your jobs are waiting, active or delayed. Default: 5')
  optional_arguments.add_argument('--wait', '-w', required = False, type = int, default = 60, metavar = 'integer', help = 'Seconds to wait before checking the queue again when it is full. Default: 60')
  optional_arguments.add_argument('--log', '-l', required = False, default = 'upload_annotations_throttled.log', metavar = 'string', help = 'Log of submitted uploads, used to resume an interrupted run. Default: upload_annotations_throttled.log')
  optional_arguments.add_argument('--enable_notifications', '-e', required = False, action = 'store_true', help = 'If set, notifications will be provided. Otherwise, notifications will only be provided for failures')

  return parser.parse_args()

# Read and check the list of uploads, including the annotation uids in each tsv header
def read_uploads(input_file):
  if not os.path.exists(input_file):
    fail('The input file does not exist: ' + str(input_file))

  uploads = []
  errors = []
  with open(input_file) as f:
    for line_number, line in enumerate(f, start = 1):
      line = line.rstrip('\n')
      if not line.strip() or line.startswith('#'):
        continue
      fields = [field.strip() for field in line.split('\t')]
      if len(fields) > 2:
        errors.append('line ' + str(line_number) + ': expected 1 or 2 tab separated columns')
        continue

      tsv = os.path.abspath(os.path.expanduser(fields[0]))
      project_id = fields[1] if len(fields) == 2 and fields[1] else None

      if project_id and not project_id.isdigit():
        errors.append('line ' + str(line_number) + ': project id is not an integer: ' + project_id)
      if not os.path.exists(tsv):
        errors.append('line ' + str(line_number) + ': tsv file does not exist: ' + tsv)
        continue

      uids = read_header_uids(tsv)
      if uids is None:
        errors.append('line ' + str(line_number) + ': could not read the header of tsv file: ' + tsv)
        continue
      if not uids:
        errors.append('line ' + str(line_number) + ': tsv file header contains no annotation uids: ' + tsv)
        continue

      uploads.append({'line': line_number, 'tsv': tsv, 'project_id': project_id, 'uids': uids, 'upload_project_id': None})

  if errors:
    fail('Problems with the input file ' + input_file + ':\n  ' + '\n  '.join(errors))
  if not uploads:
    fail('The input file contains no uploads: ' + input_file)

  return uploads

# Return the annotation uids from the header of a tsv, or None if it cannot be read
def read_header_uids(tsv):
  try:
    with open(tsv) as f:
      header = f.readline()
  except Exception:
    return None

  return [uid.strip() for uid in header.rstrip('\n').split('\t')[n_coordinate_columns:] if uid.strip()]

# Determine the project each upload goes to, and check its annotations exist there. All problems are
# reported together before anything is submitted
def resolve_projects(api_mosaic, uploads):

  # Get the uids of all annotations that originate in the global GRCh37 and GRCh38 annotation projects
  global_annotations = {}
  for config_key in ['annotations_grch37', 'annotations_grch38']:
    global_project = api_mosaic.get_project(api_mosaic.get_config('Project ids', config_key))
    for annotation in global_project.get_variant_annotations():
      global_annotations[annotation['uid']] = str(annotation['original_project_id'])

  # The annotations in user specified projects, cached by project id
  project_annotations = {}

  errors = []
  for upload in uploads:
    prefix = 'line ' + str(upload['line']) + ' (' + upload['tsv'] + '): '

    # The original projects of the global annotations, and the uids of private or custom annotations
    origin_projects = {global_annotations[uid] for uid in upload['uids'] if uid in global_annotations}
    other_uids = [uid for uid in upload['uids'] if uid not in global_annotations]

    if len(origin_projects) > 1:
      errors.append(prefix + 'annotation uids come from more than one global annotation project: ' + ', '.join(sorted(origin_projects)))
      continue

    # Without a project id, every uid must be a global annotation
    if not upload['project_id']:
      if other_uids:
        errors.append(prefix + 'annotations are not from the GRCh37 or GRCh38 annotation projects, so a project id must be given: ' + ', '.join(other_uids))
        continue
      upload['upload_project_id'] = origin_projects.pop()
      continue

    # With a project id, any global annotations must originate in that project, and the remaining
    # annotations (and versions) must exist in it
    if origin_projects and origin_projects != {upload['project_id']}:
      errors.append(prefix + 'global annotations originate in project ' + origin_projects.pop() + ', not the given project ' + upload['project_id'])
      continue
    if other_uids:
      if upload['project_id'] not in project_annotations:
        try:
          project = api_mosaic.get_project(upload['project_id'])
          project_annotations[upload['project_id']] = {annotation['uid']: {str(version['version']) for version in annotation['annotation_versions']} for annotation in project.get_variant_annotations()}
        except Exception as e:
          errors.append(prefix + 'could not get the annotations in project ' + upload['project_id'] + ': ' + ' '.join(str(e).split()))
          continue
      existing = project_annotations[upload['project_id']]
      missing = []
      for file_uid in other_uids:
        uid, _, version = file_uid.partition('@')
        if uid not in existing or (version and version not in existing[uid]):
          missing.append(file_uid)
      if missing:
        errors.append(prefix + 'annotations (or versions) do not exist in project ' + upload['project_id'] + ': ' + ', '.join(missing))
        continue
    upload['upload_project_id'] = upload['project_id']

  if errors:
    fail('Problems with the annotation uids in the tsv files:\n  ' + '\n  '.join(errors))

# Read the (tsv, project id) pairs already submitted from the log file
def read_submitted(log_file):
  submitted = set()
  if os.path.exists(log_file):
    with open(log_file) as f:
      for line in f:
        fields = line.rstrip('\n').split('\t')
        if len(fields) >= 4 and fields[3] == 'submitted':
          submitted.add((fields[1], fields[2]))

  return submitted

# Record the result of an upload, flushing so the log is current if the run is interrupted
def write_log(log, upload, status, detail):
  print(datetime.now().isoformat(timespec = 'seconds'), upload['tsv'], upload['upload_project_id'], status, detail, sep = '\t', file = log)
  log.flush()

# Count the user's jobs, across all queues, whose files are still in temp space
def get_pending_job_count(api_mosaic):
  data = api_mosaic.get('jobs', params = {'job_statuses': pending_statuses, 'per_status_start': 0, 'per_status_end': max_jobs_per_status - 1})
  return data['count']

# Block until fewer than max_jobs of the user's jobs are pending. If the queue cannot be read, keep waiting
# rather than submitting blind
def wait_for_queue(api_mosaic, max_jobs, wait):
  waiting_reported = False
  while True:
    try:
      count = get_pending_job_count(api_mosaic)
      if count < max_jobs:
        return
      if not waiting_reported:
        print(datetime.now().strftime('%H:%M:%S'), ' Queue has ', count, ' pending jobs (limit ', max_jobs, '), waiting...', sep = '')
        waiting_reported = True
    except Exception as e:
      warning('Could not read the queue status, retrying in ' + str(wait) + 's: ' + ' '.join(str(e).split()))
    time.sleep(wait)

if __name__ == "__main__":
  main()
