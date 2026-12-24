import collections
import csv
import json
import os
import re
import requests
from urllib3.util.retry import Retry
import sys

from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail

# Find the UDN cases with a diagnosis that implicates a structural variant, and in particular the
# compound heterozygotes where the diagnosis gene carries a structural variant and a short variant.
#
# Structural variants appear in two places in the Gateway genesandvariants response:
#
#   1. singleGeneVariants: variants within a gene, which can be linked to a diagnosis through the
#      gene. The variantType is often not set, so a variant is also called structural if its
#      size, worked out from the HGVS or genomic positions, is at least --min_sv_size, if its
#      breakpoints are uncertain (e.g. c.(?_-1)_(*1_?)del), or if its description mentions exons,
#      kb / Mb sizes, copy number etc.
#   2. otherGeneticFindings: SVs, CNVs, UPDs and others that are not attached to a gene, and have no
#      link to a diagnosis. These are reported as possibly implicated in a diagnosis, with the
#      evidence for the link, e.g. the participant has a diagnosis with no gene, or the finding
#      description mentions the diagnosis gene. Findings that are not structural variants (ploidy,
#      aneuploidy, UPD, repeats and methylation) are left out.
#
# To build a benchmarking cohort of all the solved cases, see build_udn_benchmark_cohort.py
#
# The Gateway responses can be downloaded, or read from the output directory of a previous run of
# this script or of summarise_udn_gateway.py (--use_cache)

# The UDN Gateway (Calypso) api
gateway_url = 'https://gateway.undiagnosed.hms.harvard.edu/api/calypso/1.0/participants'

# Only include projects named UDN<number>, e.g. UDN001459
udn_id_pattern = re.compile(r'UDN\d+')

# The cache files, shared with summarise_udn_gateway.py
projects_file = 'mosaic_projects.json'
participants_file = 'participants.json'
participant_routes = ['diagnoses', 'genesandvariants']

# Gateway variant types that are structural, or are neither structural nor short variants
structural_types = ['sv', 'cnv', 'upd']
other_types = ['repeat expansion', 'mitochondrial']

# Text in a variant description indicating a structural variant
structural_text = re.compile(r'\bexons?(?![a-z])[^.;]{0,30}(?<![a-z])(del|dup)|\b(del|dup)\w*\b[^.;]{0,30}\bexons?(?![a-z])|\d+(\.\d+)?\s*[km]b\b|\bcnv\b|copy.number|\binversion\b|\btranslocation\b|\bwhole.gene\b|\bentire.gene\b|\bmicro(deletion|duplication)\b|\b(gene|partial|multi.?exon|large|genomic)\s+(deletion|duplication)\b|\bt\(\d|\binv\(\d|\bdel\(\d|\bdup\(\d|\bLINE-?1?\s+(L1\s+)?insertion\b|\bSVA\b|\bAlu\w*\s+insertion\b|retrotransposon|\bmobile element\b', re.IGNORECASE)

# Other genetic findings that are not structural variants: changes of whole chromosomes or ploidy,
# UPDs, repeats and methylation. A finding with coordinates is only checked for the last three
aneuploidy_text = re.compile(r'\b(tri|tetra|mono)somy\b|ploid|\b(45|47|48|49),\s*X', re.IGNORECASE)
not_structural_text = re.compile(r'\bupd\b|disomy|methylation|\brepeats?\b', re.IGNORECASE)

# A variant in a gene cannot be larger than this, so larger genomic sizes are typing errors in the
# positions (the largest human gene is 2.5 Mb)
max_gene_variant_size = 5000000

# Text describing a repeat expansion, which is neither a structural nor a short variant
repeat_text = re.compile(r'\brepeat\s+(expansion|contraction)\b|\bD4Z4\b', re.IGNORECASE)

# Text in a diagnosis name indicating a structural cause
structural_diagnosis_text = re.compile(r'\b(deletion|duplication|microdeletion|microduplication|trisomy|monosomy|triploid|aneuploid|disomy|upd|translocation|inversion|ring chromosome|cnv)\b|\b\d{1,2}[pq]\d', re.IGNORECASE)

# HGVS coding positions, e.g. c.123, c.123+5, c.-12, c.*45, and a change with a range, e.g.
# c.123_456del, c.123-10_456+20dup
hgvs_position = r'([-*]?\d+)([+-]\d+)?'
hgvs_range = re.compile(r'^[cgnm]\.' + hgvs_position + r'(?:_' + hgvs_position + r')?(del|dup|ins|delins|inv|con)?([ACGTN]*)', re.IGNORECASE)
hgvs_uncertain = re.compile(r'^[cgnm]\.\(|_\(|\?', re.IGNORECASE)

# Diagnosis gene statuses and other finding statuses implicating the variant in the diagnosis
implicated_statuses = ['causative', 'contributory']

# The output columns
columns = ['udn_id', 'mosaic_project_ids', 'category', 'diagnosis_id', 'diagnosis_name', 'diagnosis_certainty', 'diagnosis_status', 'diagnosis_gene',
           'link', 'link_evidence', 'gene', 'gene_status', 'sv_source', 'sv_description', 'sv_type', 'sv_size', 'sv_evidence', 'sv_zygosity', 'sv_origin',
           'sv_classification_site', 'sv_classification_lab', 'short_variants', 'phase', 'notes']

def main():

  # Parse the command line
  args = parse_command_line()
  if not os.path.isdir(args.output_dir):
    try:
      os.makedirs(args.output_dir)
    except Exception as e:
      fail('Failed to create the output directory. Error was: ' + str(e))

  # Get the Gateway data, either from the cache or by downloading it
  if args.use_cache:
    projects = read_cache(args.output_dir, projects_file)
    participants = read_cache(args.output_dir, participants_file)
  else:
    api_mosaic = init(args)
    gateway = open_gateway(args, api_mosaic)
    projects = get_udn_projects(api_mosaic)
    write_cache(args.output_dir, projects_file, projects)
    participants = get_participants(gateway, sorted({project['name'] for project in projects}), args.threads)
    write_cache(args.output_dir, participants_file, participants)
  project_ids = collections.defaultdict(list)
  for project in projects:
    project_ids[project['name']].append(str(project['id']))

  # Find the diagnoses implicating structural variants
  rows = []
  for udn_id in sorted(participants):
    rows.extend(check_participant(udn_id, participants[udn_id], args.min_sv_size))
  for row in rows:
    row['mosaic_project_ids'] = ', '.join(project_ids.get(row['udn_id'], []))

  # Write the results and the summary
  write_results(rows, args.output)
  write_summary(rows, participants, args.examples)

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

# Make a GET request to the gateway, returning the status code and the response body. Requests
# that fail to connect, or fail with a server error, are retried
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

# Get the diagnoses and genes and variants for every participant
def get_participants(gateway, udn_ids, threads):
  print('Getting the Gateway data for ', len(udn_ids), ' participants', sep = '', file = sys.stderr)
  def get_participant(udn_id):
    return udn_id, {route: gateway_get(gateway, gateway_url + '/' + udn_id + '/' + route) for route in participant_routes}

  participants = {}
  with ThreadPoolExecutor(threads) as executor:
    for count, (udn_id, participant) in enumerate(executor.map(get_participant, udn_ids), 1):
      participants[udn_id] = participant
      if count % 250 == 0 or count == len(udn_ids):
        print('  ', count, ' of ', len(udn_ids), sep = '', file = sys.stderr)

  return participants

# Read and write the cached responses
def write_cache(output_dir, filename, data):
  try:
    with open(os.path.join(output_dir, filename), 'w') as cache_file:
      json.dump(data, cache_file)
  except Exception as e:
    fail('Failed to write ' + filename + '. Error was: ' + str(e))

def read_cache(output_dir, filename):
  path = os.path.join(output_dir, filename)
  if not os.path.exists(path):
    fail('No cached data found (' + path + '). Run without --use_cache first')
  try:
    with open(path) as cache_file:
      return json.load(cache_file)
  except Exception as e:
    fail('Failed to read ' + path + '. Error was: ' + str(e))

# Get the name from a Gateway {id, name} value, which may be null
def name(value):
  return value.get('name') if isinstance(value, dict) else value

# Get the body of a participant route if the request succeeded, otherwise None
def body(participant, route):
  response = participant.get(route) or {}
  if response.get('status') != 200 or not isinstance(response.get('body'), dict) or 'error' in response['body']:
    return None

  return response['body']

# Return true if a field holds a value, treating null and blank strings as missing
def filled(value):
  return value is not None and str(value).strip() != ''

# Classify a variant in a gene as structural, short or other, returning the classification, the
# estimated size (if known) and the evidence for the classification
def classify_variant(variant, min_sv_size):
  evidence = []
  variant_type = str(name(variant.get('variantType')) or '').strip()
  size = get_variant_size(variant)
  coding_change = str(variant.get('codingChange') or '').strip()

  # A precise, small HGVS change is a short variant whatever its type says (e.g. c.1030G>A entered
  # with the type SV), unless the genomic positions give a believable structural size
  exact_size = get_exact_hgvs_size(coding_change)
  if exact_size is not None and exact_size < min_sv_size and (size is None or size < min_sv_size):
    return 'short', size, ['HGVS ' + coding_change + (', although the variantType is ' + variant_type if variant_type.lower() in structural_types else '')]

  # Variant types that are explicitly structural, or neither structural nor short
  if variant_type.lower() in structural_types:
    return 'structural', size, ['variantType ' + variant_type]
  if variant_type.lower() in other_types:
    return 'other', size, ['variantType ' + variant_type]
  if any(repeat_text.search(str(variant.get(field) or '')) for field in ['codingChange', 'proteinChange', 'referenceSequence', 'variantTypeSpecify']):
    return 'other', size, ['described as a repeat expansion']

  # Check the size, breakpoints and descriptions
  if size is not None and size >= min_sv_size:
    evidence.append('size ' + str(size) + 'bp')
  if hgvs_uncertain.search(coding_change) and re.search(r'(del|dup|inv)', coding_change, re.IGNORECASE):
    evidence.append('uncertain breakpoints ' + coding_change)
  if re.fullmatch(r'(large\s+)?(deletion|duplication|inversion)', coding_change, re.IGNORECASE):
    evidence.append('codingChange "' + coding_change + '"')
  for field in ['codingChange', 'proteinChange', 'referenceSequence', 'variantTypeSpecify', 'functionalConsequence']:
    match = structural_text.search(str(variant.get(field) or ''))
    if match:
      evidence.append(field + ' "' + match.group(0) + '"')
  if evidence:
    return 'structural', size, evidence + (['variantType ' + variant_type] if variant_type else [])

  # Otherwise, it is a short variant if it has a description
  if variant_type or filled(coding_change) or filled(variant.get('referenceAllele')) or filled(variant.get('alternateAllele')):
    return 'short', size, ['variantType ' + variant_type] if variant_type else []

  return 'unknown', size, ['no variant description']

# Classify an other genetic finding as structural, short or other (ploidy, aneuploidy, UPD, repeats
# and methylation), returning the classification and the estimated size (if known)
def classify_finding(finding, min_sv_size):
  text = ' '.join(str(finding.get(field) or '') for field in ['variantDescription', 'variantTypeSpecify', 'referenceSequence', 'codingChange'])
  size = get_genomic_size(finding)
  if str(name(finding.get('variantType')) or '').lower() == 'upd' or not_structural_text.search(text):
    return 'other', size
  if size is None and aneuploidy_text.search(text):
    return 'other', size
  exact_size = get_exact_hgvs_size(str(finding.get('codingChange') or '').strip())
  if exact_size is not None and exact_size < min_sv_size and (size is None or size < min_sv_size):
    return 'short', exact_size

  return 'structural', size

# Estimate the size of a variant in a gene from its genomic positions, or failing that, its HGVS
def get_variant_size(variant):
  size = get_genomic_size(variant)
  if size is not None and size <= max_gene_variant_size:
    return size

  return get_hgvs_size(str(variant.get('codingChange') or '').strip())

# The size from the genomic positions, or None if they are missing or in the wrong order
def get_genomic_size(variant):
  try:
    start = int(str(variant.get('genomicPositionStart')).replace(',', ''))
    stop = int(str(variant.get('genomicPositionStop')).replace(',', ''))
  except (TypeError, ValueError):
    return None

  return stop - start + 1 if stop >= start else None

# The size of a change whose HGVS gives it exactly: a substitution, a change at a single position, or
# a range with no intronic offsets. Otherwise None
def get_exact_hgvs_size(coding_change):
  if re.match(r'^[cgnm]\.[-*]?\d+([+-]\d+)?\s*[ACGT]+\s*>\s*[ACGT]+', coding_change, re.IGNORECASE):
    return 1
  match = hgvs_range.match(coding_change)
  if not match or not match.group(5):
    return None
  _, start_offset, end, end_offset, change, sequence = match.groups()
  if change.lower() == 'ins' and not sequence:
    return None
  if end and (start_offset or end_offset):
    return None

  return get_hgvs_size(coding_change)

# Estimate the size of a variant from its HGVS description. Positions in the UTRs (- and *) cannot
# be compared with coding positions, and introns within the range are not counted, so the size is a
# lower bound for changes spanning introns
def get_hgvs_size(coding_change):
  match = hgvs_range.match(coding_change)
  if not match:
    return None
  start, start_offset, end, end_offset, change, sequence = match.groups()
  if change and change.lower() == 'ins' and sequence:
    return len(sequence)
  if not end:
    return 1 if change or '>' in coding_change else None
  if start[0] == '-' and end[0] not in '-*':
    # From the 5' UTR into the coding sequence. There is no position 0
    size = int(end) - int(start)
  else:
    if start[0] in '-*' or end[0] in '-*':
      if start[0] != end[0]:
        return None
      start, end = start[1:], end[1:]
    size = abs(int(end) - int(start)) + 1
  if size == 1 and (start_offset or end_offset):
    size = int(end_offset or 0) - int(start_offset or 0) + 1
  elif size > 1:
    # Intronic bases outside the coding range, e.g. c.300-5000_301+4000del removes at least 9002bp
    size += max(-int(start_offset or 0), 0) + max(int(end_offset or 0), 0)

  # A deletion / insertion is as large as the larger of the sequences removed and inserted
  return max(abs(size), len(sequence)) if change and change.lower() == 'delins' else abs(size)

# Describe a variant in a single string
def describe_variant(variant):
  description = []
  for field in ['referenceSequence', 'codingChange', 'proteinChange']:
    if filled(variant.get(field)):
      description.append(str(variant[field]).strip())
  if filled(variant.get('chromosome')) and filled(variant.get('genomicPositionStart')):
    position = str(variant['chromosome']) + ':' + str(variant['genomicPositionStart'])
    if filled(variant.get('genomicPositionStop')) and variant['genomicPositionStop'] != variant['genomicPositionStart']:
      position += '-' + str(variant['genomicPositionStop'])
    if filled(variant.get('referenceAllele')) or filled(variant.get('alternateAllele')):
      position += ' ' + str(variant.get('referenceAllele') or '-') + '>' + str(variant.get('alternateAllele') or '-')
    description.append(position + ' (' + str(variant.get('assembly') or 'no assembly') + ')')
  if filled(variant.get('variantTypeSpecify')):
    description.append(str(variant['variantTypeSpecify']).strip())
  if filled(variant.get('variantDescription')):
    description.append(str(variant['variantDescription']).strip())

  return ' '.join(description) or 'no description'

# Describe a short variant, with its zygosity, origin and classification
def describe_short_variant(variant):
  return describe_variant(variant) + ' [' + ', '.join(str(name(variant.get(field))) for field in ['zygosity', 'alleleOrigin', 'variantClassificationClinicalSite']) + ']'

# Work out the phase of a structural and a short variant from their parental origins
def get_phase(sv, short_variants):
  sv_origin = str(name(sv.get('alleleOrigin')) or '')
  phases = []
  for variant in short_variants:
    origin = str(name(variant.get('alleleOrigin')) or '')
    zygosity = str(name(variant.get('zygosity')) or '')
    if {sv_origin, origin} == {'Maternal', 'Paternal'}:
      phases.append('in trans (' + sv_origin.lower() + ' SV, ' + origin.lower() + ' short variant)')
    elif sv_origin and sv_origin == origin and sv_origin in ['Maternal', 'Paternal']:
      phases.append('same parental origin (' + sv_origin.lower() + '), possibly in cis')
    elif zygosity in ['Homozygous', 'Hemizygous'] and get_chromosome(sv) not in ['X', 'Y']:
      phases.append('short variant ' + zygosity.lower() + ', possibly over the deletion')
    else:
      phases.append('phase unknown (origins ' + (sv_origin or 'not set') + ' / ' + (origin or 'not set') + ')')

  return '; '.join(phases)

def get_chromosome(variant):
  return str(variant.get('chromosome') or '').upper().replace('CHR', '')

# Check a single participant, returning a row for each structural variant implicated, or possibly
# implicated, in a diagnosis
def check_participant(udn_id, participant, min_sv_size):
  rows = []
  diagnoses_body = body(participant, 'diagnoses')
  genes_body = body(participant, 'genesandvariants')
  diagnoses = (diagnoses_body or {}).get('diagnoses') or []
  if not diagnoses or not genes_body:
    return rows
  genes = genes_body.get('singleGeneVariants') or []
  findings = genes_body.get('otherGeneticFindings') or []

  # Find the genes linked to each diagnosis
  linked_genes = collections.defaultdict(list)
  for gene in genes:
    if gene.get('diagnosis'):
      linked_genes[gene['diagnosis'].get('id')].append(gene)

  # Check the variants in the genes linked to each diagnosis
  for diagnosis in diagnoses:
    for gene in linked_genes.get(diagnosis.get('id'), []):
      classified = [(variant,) + classify_variant(variant, min_sv_size) for variant in gene.get('variants') or []]
      svs = [item for item in classified if item[1] == 'structural']
      short_variants = [variant for variant, kind, _, _ in classified if kind == 'short']
      for sv, _, size, evidence in svs:
        row = new_row(udn_id, diagnosis, 'linked', 'gene ' + gene_symbol(gene) + ' is linked to the diagnosis')
        add_gene(row, gene)
        add_sv(row, 'singleGeneVariants', sv, size, evidence)
        row['short_variants'] = ' | '.join(describe_short_variant(variant) for variant in short_variants)
        if short_variants:
          row['category'] = 'compound heterozygous: SV + short variant'
          row['phase'] = get_phase(sv, short_variants)
        elif len(svs) > 1:
          row['category'] = 'multiple SVs in the diagnosis gene'
        else:
          row['category'] = 'SV in the diagnosis gene'
        row['notes'] = get_sv_notes(sv, gene, short_variants)
        rows.append(row)

  # Other genetic findings are never linked to a diagnosis, so look for evidence of a link
  for finding in findings:
    kind, size = classify_finding(finding, min_sv_size)
    if kind != 'structural':
      continue
    for diagnosis, evidence, possible_compound in link_finding(finding, diagnoses, linked_genes, genes, min_sv_size):
      row = new_row(udn_id, diagnosis, 'possible' if evidence else 'unlinked', '; '.join(evidence) or 'participant has a diagnosis, no other evidence of a link')
      add_sv(row, 'otherGeneticFindings', finding, size, ['otherGeneticFindings ' + str(name(finding.get('variantType')))])
      row['gene_status'] = name(finding.get('status'))
      if possible_compound:
        gene, short_variants = possible_compound
        add_gene(row, gene)
        row['short_variants'] = ' | '.join(describe_short_variant(variant) for variant in short_variants)
        row['phase'] = get_phase(finding, short_variants)
        row['category'] = 'possible compound heterozygous: other genetic finding + short variant in the diagnosis gene'
      else:
        row['category'] = 'other genetic finding, ' + ('possibly' if evidence else 'not shown to be') + ' implicated in a diagnosis'
      rows.append(row)

  return rows

# Find the diagnoses an other genetic finding may be implicated in, with the evidence for the link.
# Where a diagnosis gene carries a single heterozygous short variant, the finding could be the
# second hit of a compound heterozygote, so return the gene and its short variants
def link_finding(finding, diagnoses, linked_genes, genes, min_sv_size):
  links = []
  finding_text = ' '.join(str(finding.get(field) or '') for field in ['variantDescription', 'additionalDetails', 'variantTypeSpecify', 'referenceSequence', 'codingChange'])
  finding_status = str(name(finding.get('status')) or '').lower()
  for diagnosis in diagnoses:
    evidence = []
    possible_compound = None
    diagnosis_genes = linked_genes.get(diagnosis.get('id'), [])
    symbols = {gene_symbol(gene) for gene in diagnosis_genes}
    if filled(diagnosis.get('gene')):
      symbols.add(diagnosis['gene'].strip())

    # The finding mentions the diagnosis gene, or the gene entries of the diagnosis mention the finding
    for symbol in symbols:
      if re.search(r'\b' + re.escape(symbol) + r'\b', finding_text, re.IGNORECASE):
        evidence.append('finding mentions diagnosis gene ' + symbol)
    for gene in diagnosis_genes:
      if structural_text.search(str(gene.get('additionalDetails') or '')):
        evidence.append('gene ' + gene_symbol(gene) + ' additionalDetails mention a structural change')

    # The diagnosis has no gene, so it may be explained by the finding
    if not symbols:
      evidence.append('diagnosis has no gene')
    if structural_diagnosis_text.search(str(diagnosis.get('diagnosisName') or '')):
      evidence.append('diagnosis name suggests a structural cause')
    if finding_status in implicated_statuses:
      evidence.append('finding status ' + finding_status)

    # A diagnosis gene with a single heterozygous short variant, which the finding could pair with. The
    # short variant can be entered as hemizygous, as a deletion removes the other copy
    for gene in diagnosis_genes:
      classified = [(variant, classify_variant(variant, min_sv_size)[0]) for variant in gene.get('variants') or []]
      short_variants = [variant for variant, kind in classified if kind == 'short']
      if len(short_variants) == 1 and not any(kind == 'structural' for _, kind in classified) and str(name(short_variants[0].get('zygosity')) or '') in ['Heterozygous', 'Hemizygous', '']:
        if any(e.startswith('finding mentions') or e.startswith('gene ') for e in evidence):
          possible_compound = (gene, short_variants)
    links.append((diagnosis, evidence, possible_compound))

  # Only report the diagnoses with evidence of a link, unless there is none for any diagnosis
  linked = [link for link in links if link[1]]

  return linked if linked else [(diagnosis, [], None) for diagnosis in diagnoses]

def gene_symbol(gene):
  return str((gene.get('gene') or {}).get('symbol') or '')

# Notes highlighting aspects of the SV that matter for the diagnosis
def get_sv_notes(sv, gene, short_variants):
  notes = []
  if not filled(sv.get('assembly')):
    notes.append('no assembly')
  if not (filled(sv.get('chromosome')) and filled(sv.get('genomicPositionStart'))):
    notes.append('no genomic position')
  if str(name(gene.get('status')) or '').lower() not in implicated_statuses:
    notes.append('gene status ' + str(name(gene.get('status'))))
  if len(short_variants) > 1:
    notes.append(str(len(short_variants)) + ' short variants in the gene')

  return '; '.join(notes)

# Create a row for a diagnosis
def new_row(udn_id, diagnosis, link, link_evidence):
  row = {column: '' for column in columns}
  row.update({'udn_id': udn_id,
              'diagnosis_id': diagnosis.get('id'),
              'diagnosis_name': diagnosis.get('diagnosisName'),
              'diagnosis_certainty': name(diagnosis.get('certainty')),
              'diagnosis_status': name(diagnosis.get('status')),
              'diagnosis_gene': diagnosis.get('gene'),
              'link': link,
              'link_evidence': link_evidence})

  return row

def add_gene(row, gene):
  row['gene'] = gene_symbol(gene)
  row['gene_status'] = name(gene.get('status'))

def add_sv(row, source, sv, size, evidence):
  row.update({'sv_source': source,
              'sv_description': describe_variant(sv),
              'sv_type': name(sv.get('variantType')),
              'sv_size': size if size is not None else '',
              'sv_evidence': '; '.join(evidence),
              'sv_zygosity': name(sv.get('zygosity')),
              'sv_origin': name(sv.get('alleleOrigin')),
              'sv_classification_site': name(sv.get('variantClassificationClinicalSite')),
              'sv_classification_lab': name(sv.get('variantClassificationTestingLab'))})

# Write the results as tsv, to a file or stdout. The compound heterozygotes are written first
def write_results(rows, output):
  order = ['compound heterozygous: SV + short variant', 'possible compound heterozygous', 'multiple SVs', 'SV in the diagnosis gene', 'other genetic finding, possibly', 'other genetic finding, not']
  def rank(row):
    return next((index for index, category in enumerate(order) if row['category'].startswith(category)), len(order))

  output_file = open(output, 'w', newline = '') if output else sys.stdout
  writer = csv.DictWriter(output_file, fieldnames = columns, delimiter = '\t', extrasaction = 'ignore')
  writer.writeheader()
  for row in sorted(rows, key = lambda row: (rank(row), row['udn_id'])):
    writer.writerow({column: '' if value is None else value for column, value in row.items()})
  if output:
    output_file.close()

# Write a summary to stderr
def write_summary(rows, participants, max_examples):
  def write(*values):
    print(*values, sep = '', file = sys.stderr)

  diagnosed = sum(1 for participant in participants.values() if ((body(participant, 'diagnoses') or {}).get('diagnoses')))
  failed = sorted(udn_id for udn_id, participant in participants.items() if not body(participant, 'diagnoses') or not body(participant, 'genesandvariants'))
  write('')
  write('Participants checked: ', len(participants), ', with diagnoses: ', diagnosed)
  if failed:
    write('Participants without Gateway data: ', len(failed), ' (', ', '.join(failed[:max_examples]), ' ...)' if len(failed) > max_examples else ')')
  write('')
  write('Rows by category (cases):')
  categories = collections.defaultdict(set)
  counts = collections.Counter()
  for row in rows:
    categories[row['category']].add(row['udn_id'])
    counts[row['category']] += 1
  for category, count in counts.most_common():
    write('  ', str(count).rjust(5), ' rows, ', str(len(categories[category])).rjust(5), ' cases  ', category)
  write('')
  write('Cases with a structural variant linked to a diagnosis: ', len({row['udn_id'] for row in rows if row['link'] == 'linked'}))
  write('Cases with an other genetic finding possibly implicated in a diagnosis: ', len({row['udn_id'] for row in rows if row['link'] == 'possible'}))

  # Examples of the compound heterozygotes
  for label, prefix in [('Compound heterozygotes (SV + short variant in the diagnosis gene)', 'compound heterozygous'), ('Possible compound heterozygotes (other genetic finding + short variant)', 'possible compound heterozygous')]:
    examples = [row for row in rows if row['category'].startswith(prefix)]
    write('')
    write(label, ': ', len(examples), ' in ', len({row['udn_id'] for row in examples}), ' cases')
    for row in examples[:max_examples]:
      write('  ', row['udn_id'], ' ', row['gene'], ' [', row['diagnosis_certainty'], '] ', str(row['diagnosis_name'])[:60])
      write('      SV:    ', row['sv_description'], ' (', row['sv_evidence'], ')')
      write('      short: ', row['short_variants'])
      write('      phase: ', row['phase'])
    if len(examples) > max_examples:
      write('  ... ', len(examples) - max_examples, ' more')

  # The rule that classified each structural variant, so the heuristics can be reviewed
  evidence = collections.Counter()
  for row in rows:
    if row['sv_source'] == 'singleGeneVariants':
      evidence[re.sub(r' .*', '', row['sv_evidence'].split('; ')[0])] += 1
  write('')
  write('Structural variants in genes, by the first piece of evidence:')
  for rule, count in evidence.most_common():
    write('  ', str(count).rjust(5), '  ', rule)

# Input options
def parse_command_line():
  parser, groups = base_parser()

  # The Mosaic config is only needed when downloading, not when using the cache
  for action in parser._actions:
    if action.dest == 'client_config':
      action.required = False

  groups.required.add_argument('--output_dir', '-d', required = True, metavar = 'string', help = 'The directory to save the raw Gateway responses in, or read them from with --use_cache. This can be the output directory of summarise_udn_gateway.py')

  groups.optional.add_argument('--gateway_token', '-g', required = False, metavar = 'string', help = 'The UDN Gateway api token. Alternatively, set token in a [Gateway] section of the config file, or UDN_GATEWAY_TOKEN')
  groups.optional.add_argument('--use_cache', '-u', required = False, action = 'store_true', help = 'Use the responses saved in the output directory by a previous run, without downloading')
  groups.optional.add_argument('--threads', '-t', required = False, type = int, default = 8, metavar = 'integer', help = 'The number of parallel Gateway requests. Default: 8')
  groups.optional.add_argument('--min_sv_size', '-m', required = False, type = int, default = 50, metavar = 'integer', help = 'The minimum size in bp for a variant to be called structural. Default: 50')

  groups.display.add_argument('--output', '-o', required = False, metavar = 'string', help = 'Write the tsv of results to this file instead of stdout')
  groups.display.add_argument('--examples', '-x', required = False, type = int, default = 10, metavar = 'integer', help = 'The maximum number of examples to show in the summary. Default: 10')

  args = parser.parse_args()
  if not args.use_cache and not args.client_config:
    parser.error('--client_config / -c is required unless --use_cache is set')

  return args

if __name__ == "__main__":
  main()
