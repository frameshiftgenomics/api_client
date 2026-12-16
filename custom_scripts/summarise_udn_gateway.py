import collections
import datetime
import json
import os
import re
import requests
from urllib3.util.retry import Retry
import sys

from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# Download all the data the UDN Gateway (Calypso) api holds for the UDN projects in Mosaic, save
# the raw responses, and print a summary of the diagnoses, genes, variants, HPO terms and
# sequencing files, to help decide how the data should be stored in Mosaic. The raw responses
# are saved to the output directory, so the summary can be regenerated with --use_cache without
# downloading everything again

# The UDN Gateway (Calypso) api
gateway_url = 'https://gateway.undiagnosed.hms.harvard.edu/api/calypso/1.0/participants'

# Only include projects named UDN<number>, e.g. UDN001459
udn_id_pattern = re.compile(r'UDN\d+')

# The routes returning data for a single participant, and the categories accepted by the
# participant list route. The list route is the only one that returns the family id, which is
# needed for the realignedcases route
participant_routes = ['hpoterms', 'diagnoses', 'genesandvariants', 'reprocessedfiles']
list_categories = ['hpoterms', 'genesandvariants', 'diagnosed', 'reprocessed']

# The Gateway diagnosis certainties, strongest first
certainty_order = ['certain', 'highly likely', 'tentative', 'low']

# The cache files written to the output directory
projects_file = 'mosaic_projects.json'
lists_file = 'participant_lists.json'
participants_file = 'participants.json'
families_file = 'families.json'

def main():

  # Parse the command line
  args = parse_command_line()
  if not os.path.isdir(args.output_dir):
    try:
      os.makedirs(args.output_dir)
    except Exception as e:
      fail('Failed to create the output directory. Error was: ' + str(e))

  # Download the data, unless the cached responses from a previous run should be used
  if args.use_cache:
    projects = read_cache(args.output_dir, projects_file)
    lists = read_cache(args.output_dir, lists_file)
    participants = read_cache(args.output_dir, participants_file)
    families = read_cache(args.output_dir, families_file, required = False) or {}
  else:
    api_mosaic = init(args)
    gateway = open_gateway(args, api_mosaic)
    projects = get_udn_projects(api_mosaic)
    write_cache(args.output_dir, projects_file, projects)
    lists = get_participant_lists(gateway, args.start, args.end)
    write_cache(args.output_dir, lists_file, lists)
    participants = get_participants(gateway, sorted({project['name'] for project in projects}), args.threads)
    write_cache(args.output_dir, participants_file, participants)
    families = {}
    if not args.skip_families:
      families = get_families(gateway, lists, participants, args.threads)
      write_cache(args.output_dir, families_file, families)

  # Write the summary, to a file or stdout
  output_file = open(args.report, 'w') if args.report else sys.stdout
  summarise(projects, lists, participants, families, args.examples, output_file)
  if args.report:
    output_file.close()
    print('Summary written to ', args.report, sep = '', file = sys.stderr)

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
  gateway.mount('https://', requests.adapters.HTTPAdapter(pool_maxsize = args.threads, max_retries = Retry(total = 6, status_forcelist = [429], backoff_factor = 1, raise_on_status = False)))

  return gateway

# Make a GET request to the gateway, returning the status code and the response body. Errors are
# recorded rather than raised, so they can be included in the summary. Requests that fail to
# connect, or fail with a server error, are retried
def gateway_get(gateway, url, retries = 3):
  result = {'status': None, 'body': None}
  for attempt in range(retries):
    try:
      response = gateway.get(url, timeout = 120)
    except Exception as e:
      result = {'status': None, 'body': {'error': str(e)}}
      continue
    try:
      body = response.json()
    except ValueError:
      body = {'error': response.text[:500]}
    result = {'status': response.status_code, 'body': body}
    if response.status_code < 500:
      break

  return result

# Get the UDN projects from Mosaic, only keeping projects named UDN<number>
def get_udn_projects(api_mosaic):
  print('Getting the UDN projects from Mosaic', file = sys.stderr)
  try:
    projects = [{'id': project['id'], 'name': project['name'].strip()} for project in api_mosaic.get_projects(search = 'UDN') if udn_id_pattern.fullmatch(project['name'].strip()) and not project.get('is_collection')]
  except Exception as e:
    fail('Failed to get the Mosaic projects. Error was: ' + str(e))
  print('  Found ', len(projects), ' UDN projects', sep = '', file = sys.stderr)

  return projects

# Get the participant lists for each category. These include relatives, and are the only source
# of the family id and the proband id for each participant
def get_participant_lists(gateway, start, end):
  lists = {}
  for category in list_categories:
    print('Getting the participant list for category ', category, sep = '', file = sys.stderr)
    lists[category] = gateway_get(gateway, gateway_url + '?updatedCategory=' + category + '&start=' + start + '&end=' + end)

  return lists

# Get the data from each participant route for every participant
def get_participants(gateway, udn_ids, threads):
  print('Getting the Gateway data for ', len(udn_ids), ' participants', sep = '', file = sys.stderr)
  def get_participant(udn_id):
    return udn_id, {route: gateway_get(gateway, gateway_url + '/' + udn_id + '/' + route) for route in participant_routes}

  return dict(run_threaded(get_participant, udn_ids, threads))

# Get the realigned cases for the family of each participant
def get_families(gateway, lists, participants, threads):
  roster = get_roster(lists)
  family_ids = sorted({roster[udn_id]['familyId'] for udn_id in participants if udn_id in roster and roster[udn_id].get('familyId')})
  print('Getting the realigned cases for ', len(family_ids), ' families', sep = '', file = sys.stderr)
  def get_family(family_id):
    return family_id, strip_download_links(gateway_get(gateway, gateway_url + '/' + family_id + '/realignedcases'))

  return dict(run_threaded(get_family, family_ids, threads))

# Run a function over a list of values in parallel, reporting progress
def run_threaded(function, values, threads):
  results = []
  with ThreadPoolExecutor(threads) as executor:
    for count, result in enumerate(executor.map(function, values), 1):
      results.append(result)
      if count % 250 == 0 or count == len(values):
        print('  ', count, ' of ', len(values), sep = '', file = sys.stderr)

  return results

# The realigned cases include pre-signed S3 download links, which grant access to the files for
# 24 hours. Remove them so they are not stored in the cache
def strip_download_links(data):
  if isinstance(data, dict):
    for key in data:
      if key == 'downloadLink':
        data[key] = None
      else:
        strip_download_links(data[key])
  elif isinstance(data, list):
    for value in data:
      strip_download_links(value)

  return data

# Read and write the cached responses
def write_cache(output_dir, filename, data):
  try:
    with open(os.path.join(output_dir, filename), 'w') as cache_file:
      json.dump(data, cache_file)
  except Exception as e:
    fail('Failed to write ' + filename + '. Error was: ' + str(e))

def read_cache(output_dir, filename, required = True):
  path = os.path.join(output_dir, filename)
  if not os.path.exists(path):
    if required:
      fail('No cached data found (' + path + '). Run without --use_cache first')
    return None
  try:
    with open(path) as cache_file:
      return json.load(cache_file)
  except Exception as e:
    fail('Failed to read ' + path + '. Error was: ' + str(e))

# Combine the participant lists into a single record per participant, keyed on UDN id
def get_roster(lists):
  roster = {}
  for category_list in lists.values():
    if isinstance(category_list['body'], list):
      for participant in category_list['body']:
        roster[participant['udnId']] = participant

  return roster

# Get the name from a Gateway {id, name} value, which may be null
def name(value):
  return value.get('name') if isinstance(value, dict) else value

# Get the body of a participant route if the request succeeded, otherwise None
def body(participant, route):
  response = participant[route]
  if response['status'] != 200 or not isinstance(response['body'], dict) or 'error' in response['body']:
    return None

  return response['body']

# Rank a diagnosis certainty, with the strongest certainty first
def certainty_rank(certainty):
  for rank, certainty_name in enumerate(certainty_order):
    if str(certainty).lower().startswith(certainty_name):
      return rank

  return len(certainty_order)

# Return true if a field holds a value, treating null and blank strings as missing
def filled(value):
  return value is not None and str(value).strip() != ''

# Write the summary
def summarise(projects, lists, participants, families, max_examples, output_file):
  report = Report(output_file, max_examples)
  roster = get_roster(lists)

  # Collect the data for each participant
  hpo = {}
  diagnoses = {}
  genes = {}
  for udn_id, participant in participants.items():
    hpo_body = body(participant, 'hpoterms')
    if hpo_body:
      hpo[udn_id] = hpo_body
    diagnoses_body = body(participant, 'diagnoses')
    if diagnoses_body:
      diagnoses[udn_id] = diagnoses_body.get('diagnoses') or []
    genes_body = body(participant, 'genesandvariants')
    if genes_body:
      genes[udn_id] = genes_body
  all_diagnoses = [(udn_id, diagnosis) for udn_id, participant_diagnoses in diagnoses.items() for diagnosis in participant_diagnoses]
  single_genes = [(udn_id, gene) for udn_id, participant_genes in genes.items() for gene in participant_genes.get('singleGeneVariants') or []]
  other_findings = [(udn_id, finding) for udn_id, participant_genes in genes.items() for finding in participant_genes.get('otherGeneticFindings') or []]
  variants = [(udn_id, gene, variant) for udn_id, gene in single_genes for variant in gene.get('variants') or []]

  summarise_coverage(report, projects, lists, participants, roster)
  summarise_cases(report, hpo, diagnoses)
  summarise_hpo_terms(report, hpo)
  summarise_diagnoses(report, diagnoses, all_diagnoses)
  summarise_genes(report, genes, single_genes, diagnoses)
  summarise_diagnosis_gene_links(report, diagnoses, genes)
  summarise_variants(report, single_genes, variants)
  summarise_other_findings(report, genes, other_findings)
  summarise_families(report, participants, roster, families)

# Coverage of the Mosaic projects by the Gateway, and the outcome of each route
def summarise_coverage(report, projects, lists, participants, roster):
  report.section('Coverage')
  names = collections.Counter(project['name'] for project in projects)
  report.line('Mosaic UDN<number> projects', len(projects))
  report.line('Distinct UDN ids', len(names))
  report.examples('UDN ids used by more than one Mosaic project', [udn_id + ' (' + str(count) + ' projects)' for udn_id, count in sorted(names.items()) if count > 1])
  report.counts('UDN id digit count', collections.Counter(len(udn_id) - 3 for udn_id in names))

  for category, category_list in lists.items():
    if isinstance(category_list['body'], list):
      relatives = sum(1 for participant in category_list['body'] if participant.get('probandId'))
      report.line('Participant list "' + category + '"', str(len(category_list['body'])) + ' participants (' + str(relatives) + ' relatives)')
    else:
      report.line('Participant list "' + category + '"', 'failed: HTTP ' + str(category_list['status']) + ' ' + json.dumps(category_list['body'])[:100])
  report.line('Participants in any list', str(len(roster)) + ' (' + str(sum(1 for participant in roster.values() if participant.get('probandId'))) + ' relatives)')
  report.examples('Mosaic projects missing from the participant lists', sorted(set(participants) - set(roster)))
  report.examples('Mosaic projects that are relatives in the Gateway', sorted(udn_id for udn_id in participants if roster.get(udn_id, {}).get('probandId')))

  for route in participant_routes:
    outcomes = collections.Counter()
    for participant in participants.values():
      response = participant[route]
      has_error = isinstance(response['body'], dict) and 'error' in response['body']
      outcomes['HTTP ' + str(response['status']) + (' (error body)' if has_error else '')] += 1
    report.counts('Route ' + route, outcomes)
  report.examples('Participants not found by the hpoterms route', sorted(udn_id for udn_id, participant in participants.items() if not body(participant, 'hpoterms')))

# The case level information returned by the hpoterms route
def summarise_cases(report, hpo, diagnoses):
  report.section('Case level information (hpoterms route)')
  report.counts('Top level fields', collections.Counter(key for participant in hpo.values() for key in participant))
  report.counts('diagnosed', collections.Counter(participant.get('diagnosed') for participant in hpo.values()))
  report.counts('deceased', collections.Counter(participant.get('deceased') for participant in hpo.values()))
  report.counts('Clinical site', collections.Counter(name(participant.get('clinicalSite') or participant.get('clincialSite')) for participant in hpo.values()))

  # Check the diagnosed flag is consistent with the presence of diagnoses
  consistency = collections.Counter()
  for udn_id, participant in hpo.items():
    if udn_id in diagnoses:
      consistency['diagnosed ' + str(participant.get('diagnosed')) + ', ' + ('has diagnoses' if diagnoses[udn_id] else 'no diagnoses')] += 1
  report.counts('diagnosed flag vs diagnoses', consistency)

  # The participant level diagnostic status is not stored in the Gateway. It is the certainty of
  # the strongest diagnosis, or Undiagnosed if there are no diagnoses
  statuses = collections.Counter()
  for udn_id, participant_diagnoses in diagnoses.items():
    certainties = [name(diagnosis.get('certainty')) for diagnosis in participant_diagnoses if name(diagnosis.get('certainty'))]
    statuses[min(certainties, key = certainty_rank) if certainties else 'Undiagnosed'] += 1
  report.counts('Derived diagnostic status (strongest certainty)', statuses)

# The HPO terms
def summarise_hpo_terms(report, hpo):
  report.section('HPO terms (hpoterms route)')
  terms = [term for participant in hpo.values() for term in participant.get('hpoTerms') or []]
  report.line('Total terms', len(terms))
  report.distribution('Terms per participant', [len(participant.get('hpoTerms') or []) for participant in hpo.values()])
  report.counts('Term fields', collections.Counter(key for term in terms for key in term))
  report.counts('observed', collections.Counter(term.get('observed') for term in terms))
  report.counts('extractionMethod', collections.Counter(term.get('extractionMethod') for term in terms))
  report.line('Distinct terms', len({term.get('id') for term in terms}))
  report.counts('Most common terms', collections.Counter(str(term.get('id')) + ' ' + str(term.get('label')) for term in terms), limit = 15)
  report.examples('Participants with the same term more than once', [udn_id + ' ' + term_id for udn_id, participant in hpo.items() for term_id, count in collections.Counter(term.get('id') for term in participant.get('hpoTerms') or []).items() if count > 1])
  report.timestamps('Term updated', [term.get('updatedTimestamp') or term.get('updatedAt') for term in terms])

# The diagnoses
def summarise_diagnoses(report, diagnoses, all_diagnoses):
  report.section('Diagnoses (diagnoses route)')
  report.line('Total diagnoses', len(all_diagnoses))
  report.counts('Diagnoses per participant', collections.Counter(len(participant_diagnoses) for participant_diagnoses in diagnoses.values()), sort_keys = True)
  report.counts('Diagnosis fields', collections.Counter(key for _, diagnosis in all_diagnoses for key in diagnosis))
  report.line('Diagnosis ids unique', len({diagnosis.get('id') for _, diagnosis in all_diagnoses}) == len(all_diagnoses))
  for field in ['certainty', 'status', 'characterization', 'chiefMethod', 'consequences', 'majorPhenotypeDegree', 'timingAndSource']:
    report.counts(field, collections.Counter(name(diagnosis.get(field)) for _, diagnosis in all_diagnoses))
  report.counts('chiefMethodDataTypes (a list per diagnosis)', collections.Counter(name(data_type) for _, diagnosis in all_diagnoses for data_type in diagnosis.get('chiefMethodDataTypes') or []))
  report.counts('chiefMethodDataTypes per diagnosis', collections.Counter(len(diagnosis.get('chiefMethodDataTypes') or []) for _, diagnosis in all_diagnoses), sort_keys = True)
  report.counts('Certainty / status combinations', collections.Counter(str(name(diagnosis.get('certainty'))) + ' / ' + str(name(diagnosis.get('status'))) for _, diagnosis in all_diagnoses))
  report.line('Diagnoses with a blank gene field', sum(1 for _, diagnosis in all_diagnoses if not filled(diagnosis.get('gene'))))
  report.examples('Gene fields that look like multiple genes', [udn_id + ' ' + diagnosis['gene'] for udn_id, diagnosis in all_diagnoses if filled(diagnosis.get('gene')) and re.search(r'[,;/ ]', diagnosis['gene'].strip())])

  # Participants with multiple diagnoses
  multiple = {udn_id: participant_diagnoses for udn_id, participant_diagnoses in diagnoses.items() if len(participant_diagnoses) > 1}
  report.line('Participants with multiple diagnoses', len(multiple))
  report.line('  with differing certainties', sum(1 for participant_diagnoses in multiple.values() if len({name(diagnosis.get('certainty')) for diagnosis in participant_diagnoses}) > 1))
  report.line('  with differing statuses', sum(1 for participant_diagnoses in multiple.values() if len({name(diagnosis.get('status')) for diagnosis in participant_diagnoses}) > 1))
  report.examples('Participants with multiple diagnoses', [udn_id + ': ' + '; '.join(describe_diagnosis(diagnosis) for diagnosis in participant_diagnoses) for udn_id, participant_diagnoses in sorted(multiple.items(), key = lambda item: -len(item[1]))])

# Describe a diagnosis in a single line
def describe_diagnosis(diagnosis):
  return str(diagnosis.get('diagnosisName'))[:60] + ' [' + str(name(diagnosis.get('certainty'))) + ', ' + str(name(diagnosis.get('status'))) + ', gene ' + str(diagnosis.get('gene') or '-') + ']'

# The genes in the single gene variants
def summarise_genes(report, genes, single_genes, diagnoses):
  report.section('Genes (genesandvariants route, singleGeneVariants)')
  report.line('Total gene entries', len(single_genes))
  report.line('Participants with genes', sum(1 for participant_genes in genes.values() if participant_genes.get('singleGeneVariants')))
  report.counts('Genes per participant', collections.Counter(len(participant_genes.get('singleGeneVariants') or []) for participant_genes in genes.values()), sort_keys = True)
  report.counts('Gene entry fields', collections.Counter(key for _, gene in single_genes for key in gene))
  report.counts('Gene fields', collections.Counter(key for _, gene in single_genes for key in gene.get('gene') or {}))
  report.counts('Gene status', collections.Counter(name(gene.get('status')) for _, gene in single_genes))
  report.counts('Linked to a diagnosis', collections.Counter(bool(gene.get('diagnosis')) for _, gene in single_genes))
  report.counts('Gene status when not linked to a diagnosis', collections.Counter(name(gene.get('status')) for _, gene in single_genes if not gene.get('diagnosis')))
  report.line('Gene entries without an OMIM gene id', sum(1 for _, gene in single_genes if not filled((gene.get('gene') or {}).get('geneMIM'))))
  report.line('Gene entries with additionalDetails', sum(1 for _, gene in single_genes if filled(gene.get('additionalDetails'))))
  report.line('Gene entries shared in Matchmaker', sum(1 for _, gene in single_genes if filled(gene.get('yearSharedInMatchmaker')) or filled(gene.get('monthSharedInMatchmaker'))))
  report.counts('monthSharedInMatchmaker values', collections.Counter(gene.get('monthSharedInMatchmaker') for _, gene in single_genes if filled(gene.get('monthSharedInMatchmaker'))))
  symbols = collections.Counter(symbol(gene) for _, gene in single_genes)
  report.line('Distinct genes', len(symbols))
  report.counts('Most common genes', symbols, limit = 15)
  report.examples('The same gene listed more than once for a participant', [udn_id + ' ' + gene_symbol for udn_id, participant_genes in genes.items() for gene_symbol, count in collections.Counter(symbol(gene) for gene in participant_genes.get('singleGeneVariants') or []).items() if count > 1])
  undiagnosed = [udn_id for udn_id, participant_genes in genes.items() if participant_genes.get('singleGeneVariants') and not diagnoses.get(udn_id)]
  report.line('Participants with genes but no diagnosis', len(undiagnosed))
  report.counts('  Status of their genes', collections.Counter(name(gene.get('status')) for udn_id in undiagnosed for gene in genes[udn_id]['singleGeneVariants']))
  most = sorted(genes, key = lambda udn_id: -len(genes[udn_id].get('singleGeneVariants') or []))
  report.examples('Participants with the most genes', [udn_id + ': ' + ', '.join(symbol(gene) + ' (' + str(name(gene.get('status'))) + ')' for gene in genes[udn_id]['singleGeneVariants']) for udn_id in most if genes[udn_id].get('singleGeneVariants')])
  report.timestamps('Gene updated', [gene.get('updatedTimestamp') for _, gene in single_genes])

# Get the symbol of a gene entry
def symbol(gene):
  return str((gene.get('gene') or {}).get('symbol'))

# The links between diagnoses and genes
def summarise_diagnosis_gene_links(report, diagnoses, genes):
  report.section('Links between diagnoses and genes')
  linked_counts = collections.Counter()
  gene_field = collections.Counter()
  status_pairs = collections.Counter()
  multiple_genes = []
  mismatches = []
  orphans = []
  no_gene = []
  for udn_id, participant_diagnoses in diagnoses.items():
    participant_genes = (genes.get(udn_id) or {}).get('singleGeneVariants') or []
    diagnosis_ids = {diagnosis.get('id') for diagnosis in participant_diagnoses}
    by_diagnosis = collections.defaultdict(list)
    for gene in participant_genes:
      if gene.get('diagnosis'):
        by_diagnosis[gene['diagnosis'].get('id')].append(gene)
        if gene['diagnosis'].get('id') not in diagnosis_ids:
          orphans.append(udn_id + ' ' + symbol(gene) + ' -> diagnosis ' + str(gene['diagnosis']))
    for diagnosis in participant_diagnoses:
      linked = by_diagnosis.get(diagnosis.get('id'), [])
      linked_counts[len(linked)] += 1
      for gene in linked:
        status_pairs[str(name(diagnosis.get('status'))) + ' / ' + str(name(gene.get('status')))] += 1
      symbols = {symbol(gene) for gene in linked}
      has_field = filled(diagnosis.get('gene'))
      if has_field and symbols:
        gene_field['gene field matches a linked gene' if diagnosis['gene'].strip() in symbols else 'gene field differs from the linked genes'] += 1
        if diagnosis['gene'].strip() not in symbols:
          mismatches.append(udn_id + ' gene field ' + diagnosis['gene'] + ', linked ' + ', '.join(sorted(symbols)))
      elif has_field:
        gene_field['gene field, no linked gene'] += 1
      elif symbols:
        gene_field['no gene field, has linked genes'] += 1
      else:
        gene_field['no gene field, no linked gene'] += 1
        no_gene.append(udn_id + ': ' + describe_diagnosis(diagnosis) + (' (participant has other genetic findings)' if (genes.get(udn_id) or {}).get('otherGeneticFindings') else ''))
      if len(linked) > 1:
        multiple_genes.append(udn_id + ': ' + describe_diagnosis(diagnosis) + ' linked to ' + ', '.join(symbol(gene) for gene in linked))
  report.counts('Linked genes per diagnosis', linked_counts, sort_keys = True)
  report.counts('Diagnosis gene field vs linked genes', gene_field)
  report.counts('Diagnosis status / linked gene status', status_pairs)
  report.examples('Diagnoses linked to multiple genes', multiple_genes)
  report.examples('Diagnosis gene field differing from the linked genes', mismatches)
  report.examples('Genes linked to a diagnosis id the participant does not have', orphans)
  report.examples('Diagnoses with no gene', no_gene)

# The variants in the single gene variants
def summarise_variants(report, single_genes, variants):
  report.section('Variants (genesandvariants route, singleGeneVariants.variants)')
  report.line('Total variants', len(variants))
  report.counts('Variants per gene entry', collections.Counter(len(gene.get('variants') or []) for _, gene in single_genes), sort_keys = True)
  report.counts('Variant fields', collections.Counter(key for _, _, variant in variants for key in variant))
  for field in ['variantClassificationClinicalSite', 'variantClassificationTestingLab', 'variantType', 'zygosity', 'alleleOrigin', 'effect', 'strategy', 'assembly', 'variantTypeSpecify', 'functionalConsequence', 'chromosome']:
    report.counts(field, collections.Counter(name(variant.get(field)) for _, _, variant in variants), limit = 30)
  report.counts('Site classification / testing lab classification (where the lab is set)', collections.Counter(str(name(variant.get('variantClassificationClinicalSite'))) + ' / ' + str(name(variant.get('variantClassificationTestingLab'))) for _, _, variant in variants if variant.get('variantClassificationTestingLab')))

  # How completely the variants are described. A variant can only be matched to a Mosaic variant
  # by position if the chromosome, position, ref and alt are all present
  for field in ['chromosome', 'genomicPositionStart', 'genomicPositionStop', 'referenceAllele', 'alternateAllele', 'codingChange', 'proteinChange', 'referenceSequence', 'assembly']:
    report.line('Variants with ' + field, str(sum(1 for _, _, variant in variants if filled(variant.get(field)))) + ' / ' + str(len(variants)))
  located = sum(1 for _, _, variant in variants if all(filled(variant.get(field)) for field in ['chromosome', 'genomicPositionStart', 'referenceAllele', 'alternateAllele']))
  report.line('Variants with chromosome, position, ref and alt', located)
  report.line('Variants with HGVS (referenceSequence and codingChange) but no position', sum(1 for _, _, variant in variants if filled(variant.get('codingChange')) and filled(variant.get('referenceSequence')) and not filled(variant.get('genomicPositionStart'))))
  report.line('Variants with neither a position nor a coding change', sum(1 for _, _, variant in variants if not filled(variant.get('codingChange')) and not filled(variant.get('genomicPositionStart'))))
  report.line('Variants where start and stop differ', sum(1 for _, _, variant in variants if filled(variant.get('genomicPositionStart')) and filled(variant.get('genomicPositionStop')) and variant['genomicPositionStart'] != variant['genomicPositionStop']))
  report.counts('referenceSequence prefixes', collections.Counter(str(variant.get('referenceSequence') or '')[:3] for _, _, variant in variants), limit = 15)
  report.examples('referenceSequence values that are not accessions', sorted({str(variant['referenceSequence']) for _, _, variant in variants if filled(variant.get('referenceSequence')) and not re.match(r'(NM|NR|NC|XM|XR|NG|ENS)', variant['referenceSequence'].strip())}))

  # Genes with multiple variants, including those that look like compound heterozygotes
  multiple = [(udn_id, gene) for udn_id, gene in single_genes if len(gene.get('variants') or []) > 1]
  compound = [(udn_id, gene) for udn_id, gene in multiple if {'Maternal', 'Paternal'} <= {name(variant.get('alleleOrigin')) for variant in gene['variants']}]
  report.line('Gene entries with multiple variants', len(multiple))
  report.line('  with maternal and paternal variants (compound heterozygous)', len(compound))
  report.examples('Gene entries with multiple variants', [describe_gene_variants(udn_id, gene) for udn_id, gene in sorted(multiple, key = lambda item: -len(item[1]['variants']))])
  report.examples('Compound heterozygous gene entries', [describe_gene_variants(udn_id, gene) for udn_id, gene in compound])
  report.timestamps('Variant updated', [variant.get('updatedTimestamp') for _, _, variant in variants])

# Describe a gene and its variants in a single line
def describe_gene_variants(udn_id, gene):
  descriptions = [str(variant.get('codingChange') or variant.get('genomicPositionStart')) + ' ' + str(name(variant.get('zygosity'))) + ' ' + str(name(variant.get('alleleOrigin'))) + ' ' + str(name(variant.get('variantClassificationClinicalSite'))) for variant in gene['variants']]
  return udn_id + ' ' + symbol(gene) + ' (' + str(name(gene.get('status'))) + (', diagnosis ' + str(gene['diagnosis'].get('id')) if gene.get('diagnosis') else '') + '): ' + '; '.join(descriptions)

# The other genetic findings (SV, CNV, UPD, other)
def summarise_other_findings(report, genes, other_findings):
  report.section('Other genetic findings (genesandvariants route, otherGeneticFindings)')
  report.line('Total findings', len(other_findings))
  report.counts('Findings per participant', collections.Counter(len(participant_genes.get('otherGeneticFindings') or []) for participant_genes in genes.values()), sort_keys = True)
  report.counts('Finding fields', collections.Counter(key for _, finding in other_findings for key in finding))
  for field in ['variantType', 'status', 'variantClassificationClinicalSite', 'variantClassificationTestingLab', 'zygosity', 'alleleOrigin', 'effect', 'strategy', 'assembly', 'variantTypeSpecify', 'diagnosis']:
    report.counts(field, collections.Counter(str(name(finding.get(field))) for _, finding in other_findings))
  report.line('Findings with a chromosome and start position', sum(1 for _, finding in other_findings if filled(finding.get('chromosome')) and filled(finding.get('genomicPositionStart'))))
  report.examples('Finding descriptions', [udn_id + ' ' + str(name(finding.get('variantType'))) + ': ' + str(finding.get('variantDescription')) for udn_id, finding in other_findings])

# The families and their sequencing files from the realignedcases route
def summarise_families(report, participants, roster, families):
  report.section('Families and sequencing files (realignedcases route)')
  if not families:
    report.line('Families', 'not downloaded (--skip_families)')
    return
  family_ids = {roster[udn_id]['familyId'] for udn_id in participants if udn_id in roster and roster[udn_id].get('familyId')}
  report.line('Families of the Mosaic projects', len(family_ids))
  report.counts('Mosaic projects per family', collections.Counter(collections.Counter(roster[udn_id]['familyId'] for udn_id in participants if udn_id in roster).values()), sort_keys = True)
  outcomes = collections.Counter()
  for family_id in family_ids:
    response = families.get(family_id) or {'status': 'not requested', 'body': None}
    has_data = isinstance(response['body'], dict) and 'proband' in response['body']
    outcomes['HTTP ' + str(response['status']) + ('' if has_data else ' (no data)')] += 1
  report.counts('realignedcases outcome', outcomes)
  report.examples('Families failing with a server error', sorted(family_id for family_id in family_ids if (families.get(family_id) or {}).get('status') == 500))

  family_data = [families[family_id]['body'] for family_id in family_ids if isinstance((families.get(family_id) or {}).get('body'), dict) and 'proband' in families[family_id]['body']]
  report.counts('Family fields', collections.Counter(key for family in family_data for key in family))
  report.counts('Relatives per family', collections.Counter(len(family.get('relatives') or []) for family in family_data), sort_keys = True)
  report.counts('relationshipToProband', collections.Counter(relative.get('relationshipToProband') for family in family_data for relative in family.get('relatives') or []), limit = 40)

  # Sequencing requests and files for the probands and relatives
  requests_list = []
  for family in family_data:
    for request in (family.get('proband') or {}).get('sequencingRequests') or []:
      requests_list.append(('proband', request))
    for relative in family.get('relatives') or []:
      for request in relative.get('sequencingRequests') or []:
        requests_list.append(('relative', request))
  report.counts('Sequencing requests per proband', collections.Counter(len((family.get('proband') or {}).get('sequencingRequests') or []) for family in family_data), sort_keys = True)
  report.counts('Sequencing request fields', collections.Counter(key for _, request in requests_list for key in request))
  report.counts('requestType', collections.Counter(request.get('requestType') for _, request in requests_list))
  report.counts('sampleType', collections.Counter(request.get('sampleType') for _, request in requests_list), limit = 20)
  files = [(who, 'joint' if joint else 'individual', sequencing_file) for who, request in requests_list for joint, file_list in [(False, request.get('files')), (True, request.get('jointCallFiles'))] for sequencing_file in file_list or []]
  report.counts('Files by participant, call type and file type', collections.Counter(who + ', ' + call + ', ' + file_kind(sequencing_file.get('filename')) for who, call, sequencing_file in files), limit = 40)
  report.line('Families with joint called files', sum(1 for family in family_data if any(request.get('jointCallFiles') for request in (family.get('proband') or {}).get('sequencingRequests') or [])))
  report.counts('File metadata fields', collections.Counter(key for _, _, sequencing_file in files for key in sequencing_file.get('metadata') or {} if not udn_id_pattern.match(key)), limit = 40)
  report.counts('File metadata variant_type', collections.Counter((sequencing_file.get('metadata') or {}).get('variant_type') for _, _, sequencing_file in files))
  report.counts('File assembly / reference', collections.Counter(str((sequencing_file.get('metadata') or {}).get('assembly') or (sequencing_file.get('metadata') or {}).get('reference'))[:30] for _, _, sequencing_file in files))

# Classify a sequencing file by its name
def file_kind(filename):
  filename = str(filename).lower()
  index = filename.endswith(('.tbi', '.csi', '.crai', '.bai'))
  for kind in ['joint.snv_indel.vcf', 'joint.cnv.vcf', 'joint.sv.vcf', '.ped', 'snv_indel.vcf', 'hard-filtered', '.cnv.vcf', '.sv.vcf', '.cram', '.bam', 'gvcf', '.vcf']:
    if kind in filename:
      return kind.strip('.') + (' index' if index else '')

  return 'other (' + filename.rsplit('.', 1)[-1] + ')'

# Format the summary as plain text
class Report:
  def __init__(self, output_file, max_examples):
    self.output_file = output_file
    self.max_examples = max_examples

  def write(self, *values):
    print(*values, sep = '', file = self.output_file)

  def section(self, title):
    self.write('')
    self.write('=' * 100)
    self.write(title)
    self.write('=' * 100)

  def line(self, label, value):
    self.write(label, ': ', value)

  # Write the counts of each value, most common first, or sorted by value
  def counts(self, label, counter, limit = None, sort_keys = False):
    self.write('')
    self.write(label, ' (', len(counter), ' distinct values, total ', sum(counter.values()), ')')
    items = sorted(counter.items(), key = lambda item: str(item[0])) if sort_keys else counter.most_common()
    for value, count in items[:limit]:
      self.write('  ', str(count).rjust(7), '  ', value)
    if limit and len(items) > limit:
      self.write('  ', '...'.rjust(7), '  ', len(items) - limit, ' more values')

  # Write a list of examples, limited to the maximum number requested
  def examples(self, label, examples):
    self.write('')
    self.write(label, ': ', len(examples))
    for example in examples[:self.max_examples]:
      self.write('    ', example)
    if len(examples) > self.max_examples:
      self.write('    ... ', len(examples) - self.max_examples, ' more')

  def distribution(self, label, values):
    if values:
      values = sorted(values)
      self.line(label, 'min ' + str(values[0]) + ', median ' + str(values[len(values) // 2]) + ', max ' + str(values[-1]))

  def timestamps(self, label, values):
    values = [value for value in values if isinstance(value, (int, float))]
    if values:
      self.line(label, str(datetime.date.fromtimestamp(min(values))) + ' to ' + str(datetime.date.fromtimestamp(max(values))))

# Input options
def parse_command_line():
  parser, groups = base_parser()

  # The Mosaic config is only needed when downloading, not when using the cache
  for action in parser._actions:
    if action.dest == 'client_config':
      action.required = False

  groups.required.add_argument('--output_dir', '-d', required = True, metavar = 'string', help = 'The directory to save the raw Gateway responses in, or read them from with --use_cache')

  groups.optional.add_argument('--gateway_token', '-g', required = False, metavar = 'string', help = 'The UDN Gateway api token. Alternatively, set token in a [Gateway] section of the config file, or UDN_GATEWAY_TOKEN')
  groups.optional.add_argument('--use_cache', '-u', required = False, action = 'store_true', help = 'Summarise the responses saved in the output directory by a previous run, without downloading')
  groups.optional.add_argument('--skip_families', '-sf', required = False, action = 'store_true', help = 'Do not download the realigned cases (sequencing files) for each family, which is the slowest and largest download')
  groups.optional.add_argument('--threads', '-t', required = False, type = int, default = 8, metavar = 'integer', help = 'The number of parallel Gateway requests. Default: 8')
  groups.optional.add_argument('--start', '-s', required = False, default = '2000-01-01', metavar = 'string', help = 'The start date for the participant lists. Default: 2000-01-01')
  groups.optional.add_argument('--end', '-e', required = False, default = datetime.date.today().isoformat(), metavar = 'string', help = 'The end date for the participant lists. Default: today')

  groups.display.add_argument('--report', '-r', required = False, metavar = 'string', help = 'Write the summary to this file instead of stdout')
  groups.display.add_argument('--examples', '-x', required = False, type = int, default = 10, metavar = 'integer', help = 'The maximum number of examples to show for each item. Default: 10')

  args = parser.parse_args()
  if not args.use_cache and not args.client_config:
    parser.error('--client_config / -c is required unless --use_cache is set')

  return args

if __name__ == "__main__":
  main()
