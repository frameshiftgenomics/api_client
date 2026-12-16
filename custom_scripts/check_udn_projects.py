import collections as collections_module
import csv
import datetime
import json
import os
import re
import requests
from urllib3.util.retry import Retry
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# The UDN Gateway (Calypso) api
gateway_url = 'https://gateway.undiagnosed.hms.harvard.edu/api/calypso/1.0'

# The Mosaic project attribute ids holding the deceased status, clinical site and diagnostic status
deceased_attribute_id = 154
site_attribute_id = 171
diagnosed_attribute_id = 204

# Values of the Mosaic deceased attribute that mean deceased / not deceased
deceased_values = ['yes', 'true', 'deceased', '1', 'y']
living_values = ['no', 'false', 'living', 'alive', 'not deceased', '0', 'n']

# Only check projects named UDN<number>, e.g. UDN001459
udn_id_pattern = re.compile(r'UDN\d+')

# The Gateway diagnosis certainties, strongest first. The Mosaic diagnostic status attribute
# uses these same values, plus "Undiagnosed" for participants without a diagnosis
certainty_order = ['certain', 'highly likely', 'tentative', 'low']
undiagnosed_status = 'Undiagnosed'

# The Mosaic sample HPO term statuses meaning the term is observed or excluded. Terms added
# before Mosaic stored a status have no status, and are treated as observed unless
# --strict_hpo_status is set. Older excluded terms may only have is_excluded set
observed_statuses = ['observed']
excluded_statuses = ['excluded']

# The columns of the HPO term differences file
hpo_columns = ['udn_id', 'project_id', 'sample_name', 'sample_id', 'participant', 'relationship', 'hpo_id', 'label', 'gateway_observed', 'mosaic_status', 'difference']

def main():

  # Parse the command line and open the Mosaic endpoints
  args = parse_command_line()
  api_mosaic = init(args)
  gateway = open_gateway(args, api_mosaic)

  # Get all the collections, so the collection for each clinical site can be identified
  collections = {}
  try:
    for collection in api_mosaic.get_projects(only_collections = True):
      collections[collection['id']] = collection['name']
  except Exception as e:
    fail('Failed to get the Mosaic collections. Error was: ' + str(e))
  site_collection_map = read_site_collection_map(args.site_collection_map)

  # Get the Gateway participant list, which is the only source of the family id, and of the
  # relatives of each proband
  roster, relatives = get_roster(gateway)

  # Loop over all UDN projects
  results = []
  hpo_rows = []
  try:
    udn_projects = [p for p in api_mosaic.get_projects(search = 'UDN') if udn_id_pattern.fullmatch(p['name'].strip()) and not p.get('is_collection')]
  except Exception as e:
    fail('Failed to get the Mosaic projects. Error was: ' + str(e))
  for project_data in sorted(udn_projects, key = lambda p: p['name']):
    udn_id = project_data['name'].strip()
    print('Checking ', udn_id, ' (project id: ', project_data['id'], ')', sep = '', file = sys.stderr)
    results.append(check_project(api_mosaic, gateway, project_data['id'], udn_id, collections, site_collection_map, roster, relatives, args, hpo_rows))

  # Write out the results
  write_results(results, args.output, args.only_failures)
  if args.hpo_output:
    write_hpo_differences(hpo_rows, args.hpo_output)

# Open a session to the UDN Gateway. The token is read from the command line, the [Gateway]
# section of the Mosaic config file, or the UDN_GATEWAY_TOKEN environment variable
def open_gateway(args, api_mosaic):
  token = args.gateway_token
  if not token:
    try:
      token = api_mosaic.get_config('Gateway', 'token')
    except Exception:
      token = os.environ.get('UDN_GATEWAY_TOKEN')
  if not token:
    fail('No UDN Gateway token. Set --gateway_token / -g, a [Gateway] token in the config file, or UDN_GATEWAY_TOKEN')

  gateway = requests.Session()
  gateway.headers.update({'Authorization': 'Token ' + token})
  # Retry rate limited (HTTP 429) requests, waiting for the server's Retry-After or backing off
  gateway.mount('https://', requests.adapters.HTTPAdapter(max_retries = Retry(total = 6, status_forcelist = [429], backoff_factor = 1, raise_on_status = False)))

  return gateway

# Make a GET request to the gateway, returning None if the participant was not found
def gateway_get(gateway, route):
  response = gateway.get(gateway_url + '/' + route, timeout = 60)
  if response.status_code == 404:
    return None
  response.raise_for_status()

  return response.json()

# Get the Gateway participant list. This includes relatives, with the UDN id of their proband,
# and the family id of every participant. The list only includes participants whose HPO terms
# were created or updated in the date range, so the range covers all dates
def get_roster(gateway):
  try:
    participants = gateway_get(gateway, 'participants?updatedCategory=hpoterms&start=2000-01-01&end=' + datetime.date.today().isoformat())
  except Exception as e:
    fail('Failed to get the Gateway participant list. Error was: ' + str(e))
  if not isinstance(participants, list):
    fail('Failed to get the Gateway participant list. Response was: ' + json.dumps(participants)[:200])

  roster = {}
  relatives = collections_module.defaultdict(list)
  for participant in participants:
    roster[participant['udnId']] = participant
    if participant.get('probandId'):
      relatives[participant['probandId']].append(participant['udnId'])

  return roster, relatives

# Get the participant information required from the Gateway
def get_gateway_info(gateway, udn_id, roster):
  info = {'found': False, 'family_id': None, 'site': None, 'diagnosed': None, 'diagnostic_status': None, 'deceased': None, 'diagnoses': [], 'hpo_terms': []}

  # The hpoterms endpoint returns the deceased and diagnosed status and the clinical site. Note
  # that the api spells the clinical site key "clincialSite", so allow for both spellings
  participant = gateway_get(gateway, 'participants/' + udn_id + '/hpoterms')
  if not participant or 'error' in participant:
    return info
  info['found'] = True
  info['deceased'] = participant.get('deceased')
  info['diagnosed'] = participant.get('diagnosed')
  site = participant.get('clinicalSite') or participant.get('clincialSite')
  info['site'] = site.get('name') if isinstance(site, dict) else site
  info['hpo_terms'] = participant.get('hpoTerms') or []

  # Get the certainty (e.g. Certain, Highly Likely) and status of each diagnosis. The diagnostic
  # status shown in the Gateway is the certainty of the strongest diagnosis, or Undiagnosed if
  # the participant has no diagnosis
  certainties = []
  diagnoses = gateway_get(gateway, 'participants/' + udn_id + '/diagnoses')
  if diagnoses:
    for diagnosis in diagnoses.get('diagnoses', []):
      certainty = (diagnosis.get('certainty') or {}).get('name')
      status = (diagnosis.get('status') or {}).get('name')
      if certainty:
        certainties.append(certainty)
      info['diagnoses'].append(str(diagnosis.get('diagnosisName')) + ' (' + str(certainty) + ', ' + str(status) + ')')
  if certainties:
    info['diagnostic_status'] = min(certainties, key = certainty_rank)
  elif info['diagnosed'] is False:
    info['diagnostic_status'] = undiagnosed_status

  # The family id is only available from the participant list
  info['family_id'] = (roster.get(udn_id) or {}).get('familyId')

  return info

# Check a single Mosaic project against the Gateway
def check_project(api_mosaic, gateway, project_id, udn_id, collections, site_collection_map, roster, relatives, args, hpo_rows):
  result = {'udn_id': udn_id, 'project_id': project_id, 'errors': []}
  errors = result['errors']

  # Get the Gateway information
  try:
    info = get_gateway_info(gateway, udn_id, roster)
  except Exception as e:
    errors.append('Gateway request failed: ' + str(e))
    return result
  if not info['found']:
    errors.append('Participant not found in Gateway')
    return result
  result['gateway_family_id'] = info['family_id']
  result['gateway_site'] = info['site']
  result['gateway_diagnostic_status'] = info['diagnostic_status']
  result['gateway_diagnoses'] = '; '.join(info['diagnoses'])
  result['gateway_deceased'] = info['deceased']

  # Get the Mosaic project information
  try:
    project = api_mosaic.get_project(project_id)
    project_info = project.get_project()
    attributes = {attribute['id']: attribute for attribute in project.get_project_attributes()}
    pedigrees = project.get_project_pedigrees()
    samples = project.get_samples()
  except Exception as e:
    errors.append('Mosaic request failed: ' + str(e))
    return result

  # Check the deceased status
  result['mosaic_deceased'] = check_boolean_attribute(attributes, deceased_attribute_id, project_id, 'Deceased', info['deceased'], deceased_values, living_values, errors)

  # Check the diagnostic status
  mosaic_status = get_attribute_value(attributes, diagnosed_attribute_id, project_id)
  result['mosaic_diagnostic_status'] = mosaic_status
  if mosaic_status is None:
    errors.append('Diagnostic status attribute (' + str(diagnosed_attribute_id) + ') has no value')
  elif not info['diagnostic_status']:
    errors.append('Unable to determine Gateway diagnostic status (diagnosed: ' + str(info['diagnosed']) + ', no diagnosis certainty)')
  elif not same_status(mosaic_status, info['diagnostic_status']):
    errors.append('Diagnostic status mismatch: Mosaic "' + mosaic_status + '", Gateway "' + info['diagnostic_status'] + '"')

  # Check the clinical site attribute
  mosaic_site = get_attribute_value(attributes, site_attribute_id, project_id)
  result['mosaic_site'] = mosaic_site
  if mosaic_site is None:
    errors.append('Clinical site attribute (' + str(site_attribute_id) + ') has no value')
  elif not info['site'] or normalise(mosaic_site) != normalise(info['site']):
    errors.append('Clinical site mismatch: Mosaic "' + mosaic_site + '", Gateway "' + str(info['site']) + '"')

  # Check the project is in the collection for the Gateway clinical site
  member_of = {collection['id']: collection['name'] for collection in project_info.get('member_of_collections', [])}
  result['mosaic_collections'] = '; '.join(sorted(member_of.values()))
  site_collection_ids = get_site_collection_ids(info['site'], collections, site_collection_map)
  if not site_collection_ids:
    errors.append('No Mosaic collection found for Gateway site "' + str(info['site']) + '"')
  elif not set(site_collection_ids) & set(member_of):
    expected = ', '.join(collections[collection_id] for collection_id in site_collection_ids)
    errors.append('Project is not in the collection for site "' + str(info['site']) + '" (' + expected + ')')

  # Check that every sample belongs to a kindred whose id matches the Gateway family id
  sample_kindreds = {}
  for pedigree in pedigrees:
    for sample in pedigree.get('samples') or []:
      sample_kindreds[sample['id']] = pedigree
  mosaic_kindreds = set()
  for sample in samples:
    pedigree = sample_kindreds.get(sample['id'])
    if not pedigree:
      errors.append('Sample ' + str(sample['name']) + ' is not in a kindred')
      continue
    kindred_name = pedigree.get('kindred_name')
    mosaic_kindreds.add(str(kindred_name))
    if not info['family_id']:
      continue
    if str(kindred_name) != str(info['family_id']) and str(pedigree.get('kindred_id')) != str(info['family_id']):
      errors.append('Sample ' + str(sample['name']) + ' kindred "' + str(kindred_name) + '" does not match family id "' + str(info['family_id']) + '"')
  result['mosaic_kindreds'] = '; '.join(sorted(mosaic_kindreds))
  if not info['family_id']:
    errors.append('No family id returned by Gateway')

  # Check the HPO terms of the proband and family members
  if not args.skip_hpo:
    check_hpo_terms(gateway, project, project_id, udn_id, samples, info, relatives, args.strict_hpo_status, result, hpo_rows)

  return result

# Check the HPO terms, and whether they are observed, for each participant in the Gateway family
# and each sample in the Mosaic project. Mosaic samples are matched to Gateway participants by
# the UDN id in the sample name
def check_hpo_terms(gateway, project, project_id, udn_id, samples, info, relatives, strict_status, result, hpo_rows):
  errors = result['errors']
  differences = []

  # Get the Mosaic HPO terms for every sample in the project
  try:
    mosaic_terms = collections_module.defaultdict(list)
    for term in project.get_samples_hpo_terms():
      mosaic_terms[term.get('sample_id')].append(term)
  except Exception as e:
    errors.append('Failed to get the Mosaic sample HPO terms: ' + str(e))
    return

  # Match the Mosaic samples to UDN ids
  samples_by_udn_id = {}
  for sample in samples:
    match = udn_id_pattern.search(str(sample.get('name')))
    if not match:
      errors.append('Sample ' + str(sample.get('name')) + ' has no UDN id in its name, so its HPO terms were not checked')
      continue
    if match.group(0) in samples_by_udn_id:
      errors.append('Multiple samples for ' + match.group(0) + ', so the HPO terms of sample ' + str(sample.get('name')) + ' were not checked')
      continue
    samples_by_udn_id[match.group(0)] = sample

  # The participants to check are the proband, the Gateway relatives of the proband, and any
  # other participants with samples in the Mosaic project
  family = [udn_id] + sorted(set(relatives.get(udn_id, [])) - {udn_id})
  family += sorted(set(samples_by_udn_id) - set(family))
  for participant_id in family:
    relationship = 'proband' if participant_id == udn_id else ('relative' if participant_id in relatives.get(udn_id, []) else 'not a Gateway relative of the proband')

    # Get the Gateway HPO terms. The proband's terms have already been retrieved
    if participant_id == udn_id:
      gateway_terms = info['hpo_terms']
      found = True
    else:
      try:
        participant = gateway_get(gateway, 'participants/' + participant_id + '/hpoterms')
      except Exception as e:
        errors.append('Gateway HPO request failed for ' + participant_id + ': ' + str(e))
        continue
      found = bool(participant) and 'error' not in participant
      gateway_terms = (participant or {}).get('hpoTerms') or []

    # Report Gateway participants with HPO terms but no Mosaic sample
    sample = samples_by_udn_id.get(participant_id)
    if not sample:
      if gateway_terms:
        differences.append(participant_id + ': no Mosaic sample (' + str(len(gateway_terms)) + ' Gateway HPO terms)')
        for term in gateway_terms:
          hpo_rows.append(hpo_row(udn_id, project_id, None, participant_id, relationship, term.get('id'), term.get('label'), term.get('observed'), None, 'no Mosaic sample'))
      continue
    if not found:
      sample_terms = mosaic_terms.get(sample['id'], [])
      if sample_terms:
        differences.append(participant_id + ': not found in Gateway (' + str(len(sample_terms)) + ' Mosaic HPO terms)')
      continue

    # Compare the terms
    counts = compare_hpo_terms(udn_id, project_id, sample, participant_id, relationship, gateway_terms, mosaic_terms.get(sample['id'], []), strict_status, hpo_rows)
    if counts:
      differences.append(participant_id + ': ' + ', '.join(str(count) + ' ' + difference for difference, count in counts.items()))

  result['hpo_differences'] = '; '.join(differences)
  for difference in differences:
    errors.append('HPO terms differ for ' + difference)

# Compare the Gateway and Mosaic HPO terms for a single participant, recording each difference and
# returning the number of differences of each type
def compare_hpo_terms(udn_id, project_id, sample, participant_id, relationship, gateway_terms, mosaic_terms, strict_status, hpo_rows):
  counts = collections_module.OrderedDict()
  def add(hpo_id, label, gateway_observed, mosaic_status, difference):
    counts[difference] = counts.get(difference, 0) + 1
    hpo_rows.append(hpo_row(udn_id, project_id, sample, participant_id, relationship, hpo_id, label, gateway_observed, mosaic_status, difference))

  # Index the terms by HPO id. A term listed more than once in the Gateway with conflicting observed
  # values is recorded as a difference
  gateway = {}
  for term in gateway_terms:
    hpo_id = term.get('id')
    if hpo_id in gateway and gateway[hpo_id].get('observed') != term.get('observed'):
      add(hpo_id, term.get('label'), 'conflicting', None, 'conflicting observed values in Gateway')
    gateway[hpo_id] = term
  mosaic = {term.get('hpo_id'): term for term in mosaic_terms}

  for hpo_id, term in sorted(gateway.items()):
    observed = term.get('observed')
    if hpo_id not in mosaic:
      add(hpo_id, term.get('label'), observed, None, 'missing in Mosaic')
      continue
    status = get_mosaic_status(mosaic[hpo_id])
    mosaic_observed = get_mosaic_observed(status, strict_status)
    if observed is None or mosaic_observed == observed:
      continue
    if mosaic_observed is None:
      add(hpo_id, term.get('label'), observed, status, 'Mosaic status not set')
    elif isinstance(mosaic_observed, bool):
      add(hpo_id, term.get('label'), observed, status, 'observed in Gateway, excluded in Mosaic' if observed else 'not observed in Gateway, observed in Mosaic')
    else:
      add(hpo_id, term.get('label'), observed, status, 'Mosaic status ' + str(status))
  for hpo_id, term in sorted(mosaic.items()):
    if hpo_id not in gateway:
      add(hpo_id, term.get('label'), None, get_mosaic_status(term), 'not in Gateway')

  return counts

# Get the status of a Mosaic sample HPO term, allowing for older excluded terms only having
# is_excluded set
def get_mosaic_status(term):
  status = term.get('status')
  if not status and term.get('is_excluded'):
    return 'excluded'

  return status

# Convert a Mosaic HPO status to the Gateway observed value: True for observed, False for excluded,
# None for no status (if the status must be set), or the status itself for carrier, uncertain etc.
def get_mosaic_observed(status, strict_status):
  if not status:
    return None if strict_status else True
  if status in observed_statuses:
    return True
  if status in excluded_statuses:
    return False

  return status

# Create a row for the HPO term differences file
def hpo_row(udn_id, project_id, sample, participant_id, relationship, hpo_id, label, gateway_observed, mosaic_status, difference):
  return {'udn_id': udn_id,
          'project_id': project_id,
          'sample_name': sample['name'] if sample else '',
          'sample_id': sample['id'] if sample else '',
          'participant': participant_id,
          'relationship': relationship,
          'hpo_id': hpo_id,
          'label': label,
          'gateway_observed': '' if gateway_observed is None else gateway_observed,
          'mosaic_status': mosaic_status or '',
          'difference': difference}

# Write the HPO term differences as tsv
def write_hpo_differences(hpo_rows, output):
  try:
    with open(output, 'w', newline = '') as output_file:
      writer = csv.DictWriter(output_file, fieldnames = hpo_columns, delimiter = '\t', extrasaction = 'ignore')
      writer.writeheader()
      writer.writerows(hpo_rows)
  except Exception as e:
    fail('Failed to write the HPO term differences. Error was: ' + str(e))
  print('Wrote ', len(hpo_rows), ' HPO term differences to ', output, sep = '', file = sys.stderr)

# Check a Mosaic attribute holding a yes / no style value against a Gateway boolean, returning
# the Mosaic value
def check_boolean_attribute(attributes, attribute_id, project_id, label, gateway_value, true_values, false_values, errors):
  mosaic_value = get_attribute_value(attributes, attribute_id, project_id)
  if mosaic_value is None:
    errors.append(label + ' attribute (' + str(attribute_id) + ') has no value')
  elif mosaic_value.strip().lower() in true_values:
    if gateway_value is not True:
      errors.append(label + ' mismatch: Mosaic "' + mosaic_value + '", Gateway ' + str(gateway_value))
  elif mosaic_value.strip().lower() in false_values:
    if gateway_value is not False:
      errors.append(label + ' mismatch: Mosaic "' + mosaic_value + '", Gateway ' + str(gateway_value))
  else:
    errors.append('Unrecognised ' + label.lower() + ' attribute value: "' + mosaic_value + '"')

  return mosaic_value

# Rank a Gateway diagnosis certainty, with the strongest certainty first. Certainties may carry
# a description, e.g. "Low (still on differential diagnosis...)", so match on the start
def certainty_rank(certainty):
  for rank, name in enumerate(certainty_order):
    if normalise(certainty).startswith(name):
      return rank

  return len(certainty_order)

# Compare a Mosaic diagnostic status with the Gateway status, allowing for the Mosaic value
# being an abbreviated or extended form of the Gateway value, e.g. "Low" and "Low (still on...)"
def same_status(mosaic_status, gateway_status):
  mosaic_status = normalise(mosaic_status)
  gateway_status = normalise(gateway_status)

  return mosaic_status.startswith(gateway_status) or gateway_status.startswith(mosaic_status)

# Get the value of a project attribute for this project
def get_attribute_value(attributes, attribute_id, project_id):
  attribute = attributes.get(attribute_id)
  if not attribute:
    return None
  for value in attribute.get('values', []):
    if value.get('project_id') == project_id and value.get('value') not in (None, ''):
      return str(value['value'])

  return None

# Normalise a name for comparison
def normalise(name):
  return ' '.join(str(name).lower().replace('_', ' ').replace('-', ' ').split())

# Get the ids of the Mosaic collection(s) for a clinical site. An explicit map from the command
# line takes precedence, otherwise use collections whose name matches or contains the site name
def get_site_collection_ids(site, collections, site_collection_map):
  if not site:
    return []
  if normalise(site) in site_collection_map:
    return [site_collection_map[normalise(site)]] if site_collection_map[normalise(site)] in collections else []

  exact = [collection_id for collection_id, name in collections.items() if normalise(name) == normalise(site)]
  if exact:
    return exact

  return [collection_id for collection_id, name in collections.items() if normalise(site) in normalise(name)]

# Read the optional json file mapping Gateway clinical site names to Mosaic collection ids
def read_site_collection_map(filename):
  if not filename:
    return {}
  try:
    with open(filename) as map_file:
      return {normalise(site): int(collection_id) for site, collection_id in json.load(map_file).items()}
  except Exception as e:
    fail('Failed to read the site collection map. Error was: ' + str(e))

# Write the results as tsv, to a file or stdout
def write_results(results, output, only_failures):
  columns = ['udn_id', 'project_id', 'status', 'gateway_family_id', 'mosaic_kindreds', 'gateway_site', 'mosaic_site', 'mosaic_collections',
             'gateway_deceased', 'mosaic_deceased', 'gateway_diagnostic_status', 'mosaic_diagnostic_status', 'gateway_diagnoses', 'hpo_differences', 'errors']
  output_file = open(output, 'w', newline = '') if output else sys.stdout
  writer = csv.DictWriter(output_file, fieldnames = columns, delimiter = '\t', extrasaction = 'ignore')
  writer.writeheader()

  failures = 0
  for result in results:
    if result['errors']:
      failures += 1
    elif only_failures:
      continue
    row = dict(result)
    row['status'] = 'FAIL' if result['errors'] else 'PASS'
    row['errors'] = ' | '.join(result['errors'])
    writer.writerow(row)

  if output:
    output_file.close()
  print('Checked ', len(results), ' projects, ', failures, ' with discrepancies', sep = '', file = sys.stderr)

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.optional.add_argument('--gateway_token', '-g', required = False, metavar = 'string', help = 'The UDN Gateway api token. Alternatively, set token in a [Gateway] section of the config file, or UDN_GATEWAY_TOKEN')
  groups.optional.add_argument('--site_collection_map', '-m', required = False, metavar = 'string', help = 'A json file mapping Gateway clinical site names to Mosaic collection ids. If omitted, collections are matched on name')

  groups.optional.add_argument('--skip_hpo', '-sh', required = False, action = 'store_true', help = 'Do not check the HPO terms')
  groups.optional.add_argument('--strict_hpo_status', '-ss', required = False, action = 'store_true', help = 'Report Mosaic HPO terms with no status as differences. By default, terms with no status are treated as observed')

  groups.display.add_argument('--output', '-o', required = False, metavar = 'string', help = 'Write the tsv report to this file instead of stdout')
  groups.display.add_argument('--hpo_output', '-ho', required = False, metavar = 'string', help = 'Write every HPO term difference, one per row, to this tsv file')
  groups.display.add_argument('--only_failures', '-of', required = False, action = 'store_true', help = 'Only output projects with discrepancies')

  return parser.parse_args()

if __name__ == "__main__":
  main()
