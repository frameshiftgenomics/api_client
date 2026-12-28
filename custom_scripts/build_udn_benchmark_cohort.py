import collections
import csv
import json
import os
import re
import sys

from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail
import find_udn_sv_diagnoses as udn_sv

# Build the cohort of solved UDN cases used to benchmark the variant workflows, from the UDN Gateway
# diagnoses, genes and variants. One row is written for each solved case and Mosaic project, with:
#
#   arm      sv_short   a diagnosis gene carries a structural and a short variant
#            sv         the diagnosis is explained by structural variants only
#            short      the diagnosis is explained by short variants only
#            other      only repeats, aneuploidy, UPD, mitochondrial or methylation changes
#            none       solved, but no variant is recorded
#            A case with several solved diagnoses is given the first arm that applies, and the
#            variants of all of them are listed
#   status   include    nothing needs checking
#            review     see review_reasons. This includes likely misses: cases that look as though
#                       a structural variant or a second variant was not entered
#            exclude    the arms other and none, unless there is a sign of a structural variant, and
#                       cases that also need a repeat expansion, as these are not in Mosaic
#
# A case is solved if a diagnosis has a certainty in solved_certainties and a status in
# solved_statuses. A diagnosis with the certainty but no status is included for review.
#
# This only describes what the Gateway says. Whether the variants are in the vcf files, or in Mosaic,
# has to be checked separately before a case can be used.
#
# The Gateway has been seen to give chromosome 4 for genes on chromosome 5, and 12 for those on 11,
# with the right position. The chromosomes are therefore checked against the gene in Mosaic, or the
# cytoband in the description of an other genetic finding, and corrected. Both are in the output.
#
# The family structure counts sequenced relatives only, using the project's proband.
#
# Other genetic findings are not linked to a diagnosis in the Gateway, so a person has to say whether
# they explain it. --decisions gives those answers, in a tsv with a line for each finding and diagnosis:
#
#   udn_id, diagnosis_id, finding    the finding as described by find_udn_sv_diagnoses.py
#   explains_diagnosis               yes: used without a review of the link. no: not linked to this
#                                    diagnosis. unsure: the case is excluded. Anything else is ignored
#   status_counted_as                the status to use for a diagnosis that has none in the Gateway
#   correct_assembly,                optional: used instead of a wrong value in the Gateway
#   correct_chromosome, correct_stop
#
# Anything else that needs checking, such as a missing position, still does.
#
#   python3 custom_scripts/build_udn_benchmark_cohort.py -c config.ini -d udn_cohort -o cohort.tsv
#
# With --output, the diagnostic variants are also written to <output>_variants.json, for the scripts that look for
# them in Mosaic and the vcf files.
#
# The responses are saved in the output directory. With --use_cache they are read from there, and
# --client_config is only needed if the gene or family information was not saved. It is read only: it
# makes no changes in Mosaic or the Gateway.

solved_certainties = ['certain', 'highly likely']
solved_statuses = ['causative', 'contributory']

# The cache files, in addition to those of find_udn_sv_diagnoses.py
genes_file = 'gene_chromosomes.json'
families_file = 'mosaic_families.json'

# The chromosomes the Gateway gets wrong: {reported: actual}
swapped_chromosomes = {'4': '5', '12': '11'}

# Diagnostic methods and variant strategies that find structural variants
structural_methods = re.compile(r'array|karyotype|del/dup|mlpa|optical genome', re.IGNORECASE)
recessive_text = re.compile(r'\brecessive\b', re.IGNORECASE)

# The chromosomes named by the description of a finding: cytobands, and the chromosomes of a
# translocation or inversion, e.g. 5q23.3, t(5;7)(q31.3q34), inv(7)(p11.2p21.1)
cytoband = re.compile(r'(?<![\w.])(\d{1,2}|X|Y)[pq]\d', re.IGNORECASE)
rearrangement = re.compile(r'\b(?:t|inv|del|dup)\((\d{1,2}|X|Y)(?:;(\d{1,2}|X|Y))?\)', re.IGNORECASE)

# HGVS that gives the position of a structural variant without genomic positions
locating_hgvs = re.compile(r'^(N[CMR]_[\d.]+:?\s*)?[cgnm]\.[-*]?\d+([+-]\d+)?(_[-*]?\d+([+-]\d+)?)?\s*(del|dup|ins|inv)', re.IGNORECASE)

arms = ['sv_short', 'sv', 'short', 'other', 'none']
columns = ['udn_id', 'project_id', 'arm', 'status', 'review_reasons', 'diagnoses', 'genes', 'inheritance', 'family_structure', 'sequenced_samples',
           'other_affected_sequenced', 'structural_variants', 'sv_types', 'sv_sizes', 'short_variants', 'other_variants', 'chromosome_corrections', 'notes']

def main():
  args = parse_command_line()
  if not os.path.isdir(args.output_dir):
    try:
      os.makedirs(args.output_dir)
    except Exception as e:
      fail('Failed to create the output directory. Error was: ' + str(e))
  api_mosaic = init(args) if args.client_config else None

  # Get the Gateway data, either from the cache or by downloading it
  if args.use_cache:
    projects = udn_sv.read_cache(args.output_dir, udn_sv.projects_file)
    participants = udn_sv.read_cache(args.output_dir, udn_sv.participants_file)
  else:
    gateway = udn_sv.open_gateway(args, api_mosaic)
    projects = udn_sv.get_udn_projects(api_mosaic)
    udn_sv.write_cache(args.output_dir, udn_sv.projects_file, projects)
    participants = udn_sv.get_participants(gateway, sorted({project['name'] for project in projects}), args.threads)
    udn_sv.write_cache(args.output_dir, udn_sv.participants_file, participants)
  project_ids = collections.defaultdict(list)
  for project in projects:
    project_ids[project['name']].append(project['id'])

  # Find the solved cases, then get the genes and families for these cases only
  decisions = read_decisions(args.decisions) if args.decisions else {}
  cases = [case for case in (get_case(udn_id, participants[udn_id], args.min_sv_size, decisions.get(udn_id, [])) for udn_id in sorted(participants)) if case]
  symbols = sorted({variant['gene'] for case in cases for variant in case['variants'] if variant['gene'] and variant['chromosome']})
  genes = get_mosaic_data(api_mosaic, args, genes_file, symbols, get_gene_chromosomes, 'gene locations')
  families = get_mosaic_data(api_mosaic, args, families_file, [str(project_id) for case in cases for project_id in project_ids.get(case['udn_id'], [])], get_family, 'families')

  warn_unused_decisions(decisions)

  rows = []
  for case in cases:
    correct_chromosomes(case, genes)
    for project_id in project_ids.get(case['udn_id'], []):
      rows.append(build_row(case, project_id, len(project_ids[case['udn_id']]), families.get(str(project_id))))
  rows.sort(key = lambda row: (arms.index(row['arm']), ['include', 'review', 'exclude'].index(row['status']), row['udn_id']))
  write_rows(rows, args.output)
  if args.output:
    write_variants(cases, rows, args.output)
  write_summary(rows, participants)

##################
# Decisions about the findings
##################

# The answers for each participant. Those that were not reviewed are left out
def read_decisions(path):
  decisions = collections.defaultdict(list)
  with open(path, newline = '') as decisions_file:
    reader = csv.DictReader(decisions_file, delimiter = '\t')
    missing = [column for column in ['udn_id', 'diagnosis_id', 'finding', 'explains_diagnosis'] if column not in (reader.fieldnames or [])]
    if missing:
      fail('The decisions file has no column ' + ', '.join(missing))
    for line in reader:
      line = {column: ' '.join(str(value or '').split()) for column, value in line.items() if column}
      if line['explains_diagnosis'] in ['yes', 'no', 'unsure']:
        decisions[line['udn_id']].append({**line, 'used': False})

  return decisions

# The answers about a finding, by diagnosis
def get_decisions(case, finding):
  description = ' '.join(udn_sv.describe_variant(finding).split())
  matches = {line['diagnosis_id']: line for line in case['decisions'] if line['finding'] == description}
  for line in matches.values():
    line['used'] = True

  return matches

# The finding with the values that were corrected by hand
def correct_finding(finding, decided):
  corrected = dict(finding)
  for column, field in [('correct_assembly', 'assembly'), ('correct_chromosome', 'chromosome'), ('correct_stop', 'genomicPositionStop')]:
    value = next((line[column] for line in decided if line.get(column)), None)
    if value:
      corrected[field] = value

  return corrected

# The Gateway can change after a decision is made, which must not go unnoticed
def warn_unused_decisions(decisions):
  unused = [line for lines in decisions.values() for line in lines if not line['used']]
  for line in unused:
    print('WARNING: decision not used, as the finding or solved diagnosis was not found: ', line['udn_id'], ', diagnosis ', line['diagnosis_id'], ', ', line['finding'], sep = '', file = sys.stderr)

##################
# Mosaic data
##################

# Get information from Mosaic for a list of values, using the cache for those already there when
# --use_cache is set. Failures are not cached, so that they are tried again
def get_mosaic_data(api_mosaic, args, filename, values, function, label):
  data = {}
  if args.use_cache and os.path.exists(os.path.join(args.output_dir, filename)):
    data = udn_sv.read_cache(args.output_dir, filename)
  missing = [value for value in dict.fromkeys(values) if value not in data]
  if not missing:
    return data
  if not api_mosaic:
    print('WARNING: no ', label, ' for ', len(missing), ' of ', len(set(values)), '. Set --client_config to get them from Mosaic', sep = '', file = sys.stderr)
    return data

  print('Getting the ', label, ' from Mosaic (', len(missing), ')', sep = '', file = sys.stderr)
  def get_value(value):
    try:
      return value, function(api_mosaic, value), None
    except Exception as e:
      return value, None, ' '.join(str(e).split())
  errors = []
  with ThreadPoolExecutor(args.threads) as executor:
    for value, result, error in executor.map(get_value, missing):
      if error:
        errors.append(str(value) + ': ' + error)
      else:
        data[value] = result
  if errors:
    print('WARNING: failed to get the ', label, ' for ', len(errors), ', e.g. ', errors[0], sep = '', file = sys.stderr)
  udn_sv.write_cache(args.output_dir, filename, data)

  return data

# The chromosomes Mosaic has for a gene. A gene can have more than one
def get_gene_chromosomes(api_mosaic, symbol):
  return sorted({re.sub(r'^chr', '', str(gene['chr'])) for gene in api_mosaic.get_genes(gene = symbol, region = True) if str(gene.get('gene_name')).upper() == symbol.upper() and gene.get('chr')})

# The family of the project's proband, counting the relatives with sequencing data. The routes are
# requested directly, since get_project exits the script on an error
def get_family(api_mosaic, project_id):
  path = 'projects/' + str(project_id) + '/pedigrees'
  for pedigree in api_mosaic.get(path) or []:
    graph = api_mosaic.get(path + '/' + str(pedigree['kindred_id']) + '/graph')
    members = {member['sample_id']: member for member in graph.get('members') or []}
    proband = members.get(graph.get('proband_sample_id'))
    if not proband:
      continue
    sequenced = {sample_id for sample_id, member in members.items() if member.get('has_sequencing_data')}
    others = [members[sample_id] for sample_id in sequenced if sample_id != proband['sample_id']]

    return {'proband_sequenced': proband['sample_id'] in sequenced,
            'mother': proband.get('maternal_id') in sequenced,
            'father': proband.get('paternal_id') in sequenced,
            'sequenced': len(sequenced),
            'affected': sum(1 for member in others if str(member.get('affection_status')) in ('2', 'Affected'))}

  return {'no_proband': True}

##################
# Finding the solved cases
##################

# Get the solved diagnoses of a participant with the variants that explain them, or None if there
# are none
def get_case(udn_id, participant, min_sv_size, decisions = ()):
  diagnoses = [diagnosis for diagnosis in (udn_sv.body(participant, 'diagnoses') or {}).get('diagnoses') or [] if is_solved(diagnosis)]
  if not diagnoses:
    return None
  body = udn_sv.body(participant, 'genesandvariants') or {}
  genes = body.get('singleGeneVariants') or []
  findings = body.get('otherGeneticFindings') or []
  case = {'udn_id': udn_id, 'diagnoses': diagnoses, 'variants': [], 'reasons': [], 'misses': [], 'notes': [], 'decisions': decisions, 'confirmed': [], 'undecidable': [], 'has_status': False}
  if not udn_sv.body(participant, 'genesandvariants'):
    case['reasons'].append('the Gateway genes and variants could not be read')

  # The variants in the genes linked to a solved diagnosis
  solved_ids = {diagnosis.get('id') for diagnosis in diagnoses}
  linked_genes = collections.defaultdict(list)
  for gene in genes:
    diagnosis_id = (gene.get('diagnosis') or {}).get('id')
    status = status_of(gene)
    if diagnosis_id in solved_ids and status not in ['candidate', 'rejected']:
      linked_genes[diagnosis_id].append(gene)
      for variant in gene.get('variants') or []:
        kind, size, evidence = udn_sv.classify_variant(variant, min_sv_size)
        add_variant(case, variant, kind, size, udn_sv.gene_symbol(gene), evidence)

  add_findings(case, findings, linked_genes, genes, min_sv_size)
  find_misses(case, genes, linked_genes, min_sv_size)

  return case

def status_of(value):
  return str(udn_sv.name(value.get('status')) or '').strip().lower()

def is_solved(diagnosis):
  certainty = str(udn_sv.name(diagnosis.get('certainty')) or '').strip().lower()

  return certainty in solved_certainties and status_of(diagnosis) in solved_statuses + ['']

def add_variant(case, variant, kind, size, gene, evidence, source = 'gene'):
  chromosome = udn_sv.get_chromosome(variant).strip()
  case['variants'].append({'variant': variant, 'kind': 'other' if kind == 'unknown' else kind, 'size': size, 'gene': gene, 'source': source, 'chromosome': chromosome,
                           'actual_chromosome': chromosome, 'origin': str(udn_sv.name(variant.get('alleleOrigin')) or ''), 'zygosity': str(udn_sv.name(variant.get('zygosity')) or '')})
  if kind == 'structural':
    label = (gene or 'finding') + ' SV'
    located = udn_sv.filled(variant.get('chromosome')) and udn_sv.filled(variant.get('genomicPositionStart'))
    if udn_sv.describe_variant(variant) == 'no description':
      case['reasons'].append(label + ' has no description')
    elif not located and locating_hgvs.match(str(variant.get('codingChange') or '').strip()):
      case['notes'].append(label + ' is only located by its HGVS')
    elif not located:
      case['reasons'].append(label + (' has a position but no chromosome' if udn_sv.filled(variant.get('genomicPositionStart')) else ' has no genomic position'))
    elif not udn_sv.filled(variant.get('assembly')):
      case['reasons'].append(label + ' has no assembly')
    genomic_size = udn_sv.get_genomic_size(variant)
    if located and udn_sv.filled(variant.get('genomicPositionStop')) and genomic_size is None:
      case['reasons'].append(label + ' stops before it starts')
    exact_size = udn_sv.get_exact_hgvs_size(str(variant.get('codingChange') or '').strip())
    if gene and genomic_size and genomic_size > udn_sv.max_gene_variant_size:
      case['reasons'].append(label + ' genomic positions are ' + str(genomic_size) + ' bp apart')
    elif genomic_size and exact_size and genomic_size != exact_size:
      case['reasons'].append(label + ' is ' + str(genomic_size) + ' bp by position, but ' + str(exact_size) + ' bp by HGVS')
  if kind == 'unknown':
    case['notes'].append((gene or 'finding') + ' variant has no description')
  if any('although the variantType' in item for item in evidence):
    case['notes'].append((gene or 'finding') + ' ' + str(variant.get('codingChange')) + ' is a short variant with an SV / CNV type')

# Other genetic findings are never linked to a diagnosis in the Gateway, so these always need a
# review, unless the same variant is also entered in the diagnosis gene, or a decision was made
def add_findings(case, findings, linked_genes, genes, min_sv_size):
  for finding in findings:
    status = status_of(finding)
    if status in ['candidate', 'rejected']:
      continue
    kind, size = udn_sv.classify_finding(finding, min_sv_size)
    links = [link for link in udn_sv.link_finding(finding, case['diagnoses'], linked_genes, genes, min_sv_size) if link[1]]
    decided = get_decisions(case, finding)
    if any(line['explains_diagnosis'] == 'unsure' for line in decided.values()):
      case['undecidable'].append('unsure whether the finding explains the diagnosis: ' + udn_sv.describe_variant(finding))
    answers = [(link, decided.get(str(link[0].get('id')))) for link in links]
    confirmed = [line for _, line in answers if line and line['explains_diagnosis'] == 'yes']
    if links and all(line and line['explains_diagnosis'] == 'no' for _, line in answers):
      case['notes'].append('finding does not explain the diagnosis: ' + udn_sv.describe_variant(finding))
      continue
    links = [link for link, line in answers if not line or line['explains_diagnosis'] != 'no']
    if confirmed:
      finding = correct_finding(finding, confirmed)
      case['confirmed'].append(finding)
      case['has_status'] = case['has_status'] or any(line.get('status_counted_as', '').lower() in solved_statuses for line in confirmed)
    if not links:
      case['misses'].append('unlinked other genetic finding: ' + udn_sv.describe_variant(finding))
      continue

    # A finding that describes a structural variant already found in the diagnosis gene. Only its
    # position is of use, if that in the gene is missing
    text = str(finding.get('variantDescription') or '') + ' ' + str(finding.get('additionalDetails') or '')
    known = next((variant for variant in case['variants'] if variant['kind'] == kind == 'structural' and variant['gene'] and (overlaps(variant['variant'], finding) or re.search(r'\b' + re.escape(variant['gene']) + r'\b', text, re.IGNORECASE))), None)
    if known:
      # The confirmed finding locates the variant in the gene, if that can't
      if confirmed and not is_located(known['variant']) and is_located(finding):
        label = known['gene'] + ' SV '
        case['reasons'] = [reason for reason in case['reasons'] if not reason.startswith(label)]
        chromosome = udn_sv.get_chromosome(finding).strip()
        known.update({'variant': finding, 'size': size, 'chromosome': chromosome, 'actual_chromosome': chromosome})
      case['notes'].append(known['gene'] + ' SV is also an other genetic finding: ' + udn_sv.describe_variant(finding))
      continue

    # Give the finding the gene it could be a compound heterozygote with
    compound = next((link[2] for link in links if link[2]), None)
    add_variant(case, finding, kind, size, udn_sv.gene_symbol(compound[0]) if compound and kind == 'structural' else '', [], 'finding')
    if kind == 'structural' and not confirmed:
      case['reasons'].append('SV is an other genetic finding, link to the diagnosis inferred (' + '; '.join(sorted({item for link in links for item in link[1]})) + ')')
      if not status:
        case['reasons'].append('the finding has no status')

def is_located(variant):
  return udn_sv.filled(variant.get('chromosome')) and udn_sv.filled(variant.get('genomicPositionStart'))

# Whether a gene's variant is a finding that was confirmed. The assembly is not compared, as either can be wrong
def is_confirmed(case, variant):
  fields = ['genomicPositionStart', 'genomicPositionStop']

  return any(is_located(finding) and is_located(variant) and all(str(finding.get(field)).strip() == str(variant.get(field)).strip() for field in fields) for finding in case['confirmed'])

# Whether two variants overlap by position. The assembly has to match
def overlaps(variant, finding):
  try:
    positions = [int(str(value.get(field)).replace(',', '')) for value in [variant, finding] for field in ['genomicPositionStart', 'genomicPositionStop']]
  except ValueError:
    return False

  return udn_sv.get_chromosome(variant) == udn_sv.get_chromosome(finding) and variant.get('assembly') == finding.get('assembly') and positions[0] <= positions[3] and positions[2] <= positions[1]

# Signs that a structural variant, or a second variant, was not entered
def find_misses(case, genes, linked_genes, min_sv_size):
  misses = case['misses']
  has_sv = any(variant['kind'] == 'structural' for variant in case['variants'])
  linked = [gene for values in linked_genes.values() for gene in values]
  if not has_sv:
    for gene in linked:
      match = udn_sv.structural_text.search(str(gene.get('additionalDetails') or ''))
      if match:
        misses.append(udn_sv.gene_symbol(gene) + ' details mention "' + match.group(0) + '"')
    for diagnosis in case['diagnoses']:
      methods = [str(udn_sv.name(method)) for method in [diagnosis.get('chiefMethod')] + (diagnosis.get('chiefMethodDataTypes') or []) if method]
      found = sorted({match.group(0).lower() for match in map(structural_methods.search, methods) if match})
      if found:
        misses.append('diagnosed by ' + ', '.join(found) + ', but no SV is recorded')
      if udn_sv.structural_diagnosis_text.search(str(diagnosis.get('diagnosisName') or '')) and not any(variant['kind'] == 'other' for variant in case['variants']):
        misses.append('the diagnosis name suggests a structural cause, but no SV is recorded')
    strategies = sorted({str(udn_sv.name(variant['variant'].get('strategy'))) for variant in case['variants'] if variant['kind'] == 'short' and structural_methods.search(str(udn_sv.name(variant['variant'].get('strategy')) or ''))})
    if strategies:
      misses.append('a variant was found by ' + ', '.join(strategies) + ', but no SV is recorded')

  # A structural variant in a causative gene that is not linked to any diagnosis
  for gene in genes:
    if not gene.get('diagnosis') and status_of(gene) in solved_statuses:
      if any(udn_sv.classify_variant(variant, min_sv_size)[0] == 'structural' and not is_confirmed(case, variant) for variant in gene.get('variants') or []):
        misses.append('SV in ' + status_of(gene) + ' gene ' + udn_sv.gene_symbol(gene) + ', which is not linked to a diagnosis')

  # A single heterozygous variant in a recessive diagnosis. The Gateway has no mode of inheritance, so
  # it can only be told from the diagnosis name. Otherwise this could be a dominant diagnosis
  names = {diagnosis.get('id'): str(diagnosis.get('diagnosisName') or '') for diagnosis in case['diagnoses']}
  for diagnosis_id, values in linked_genes.items():
    for gene in values:
      variants = [variant for variant in case['variants'] if variant['gene'] == udn_sv.gene_symbol(gene)]
      if len(variants) == 1 and variants[0]['zygosity'] == 'Heterozygous':
        if recessive_text.search(names[diagnosis_id]):
          misses.append(udn_sv.gene_symbol(gene) + ' has a single heterozygous variant in a recessive diagnosis')
        elif variants[0]['origin'] in ['Maternal', 'Paternal']:
          case['notes'].append(udn_sv.gene_symbol(gene) + ' has a single inherited heterozygous variant: dominant, or a second variant is missing')

##################
# Building the rows
##################

# Check the chromosome of each variant against its gene, or the cytoband of a finding, and correct
# those the Gateway is known to get wrong
def correct_chromosomes(case, genes):
  case['corrections'] = []
  for variant in case['variants']:
    reported = variant['chromosome']
    if not reported:
      continue
    if variant['source'] == 'finding':
      description = str(variant['variant'].get('variantDescription') or '')
      expected = sorted({chromosome.upper() for chromosome in cytoband.findall(description) + [value for match in rearrangement.findall(description) for value in match] if chromosome})
      label = 'finding'
    else:
      expected = genes.get(variant['gene']) or []
      label = variant['gene']
    if reported == 'MT':
      reported = 'M'
    expected = ['M' if chromosome == 'MT' else chromosome for chromosome in expected]
    swapped = swapped_chromosomes.get(reported)
    if reported in expected:
      continue
    if swapped in expected:
      variant['actual_chromosome'] = swapped
      case['corrections'].append(label + ' chr' + reported + ' -> chr' + swapped)
    elif expected:
      case['reasons'].append(label + ' is on chr' + '/'.join(expected) + ', but the Gateway gives chr' + reported)
    elif swapped:
      case['reasons'].append(label + ' chr' + reported + ' may be chr' + swapped + ' (Gateway error), and could not be checked')

def get_arm(variants):
  genes = {kind: {variant['gene'] for variant in variants if variant['kind'] == kind and variant['gene']} for kind in ['structural', 'short']}
  kinds = {variant['kind'] for variant in variants}
  if genes['structural'] & genes['short']:
    return 'sv_short'

  return 'sv' if 'structural' in kinds else 'short' if 'short' in kinds else 'other' if kinds else 'none'

# The inheritance shown by the zygosity and origin of the variants in each gene
def get_inheritance(variants):
  patterns = []
  genes = collections.defaultdict(list)
  for variant in variants:
    genes[variant['gene']].append(variant)
  for gene, values in genes.items():
    zygosities = {variant['zygosity'] for variant in values}
    origins = [variant['origin'] for variant in values]
    if gene and len(values) > 1:
      pattern = 'compound het, in trans' if {'Maternal', 'Paternal'} <= set(origins) else 'compound het, phase unconfirmed'
    elif 'Homozygous' in zygosities:
      pattern = 'homozygous'
    elif 'Hemizygous' in zygosities:
      pattern = 'hemizygous, ' + (origins[0].lower() or 'unknown origin')
    elif 'Mosaic' in zygosities or 'Somatic' in origins:
      pattern = 'mosaic'
    elif 'De Novo' in origins:
      pattern = 'de novo'
    elif set(origins) & {'Maternal', 'Paternal', 'Biparental'}:
      pattern = 'inherited, ' + origins[0].lower()
    else:
      pattern = 'unknown'
    patterns.append((gene + ': ' if gene and len(genes) > 1 else '') + pattern)

  return '; '.join(patterns)

def get_family_structure(family):
  if family is None:
    return 'not available'
  if family.get('no_proband'):
    return 'no proband'
  if not family['proband_sequenced']:
    return 'proband not sequenced'
  parents = [parent for parent in ['mother', 'father'] if family[parent]]
  others = family['sequenced'] - 1 - len(parents)
  structure = {0: 'singleton', 1: 'duo (' + ''.join(parents) + ')', 2: 'trio'}[len(parents)]

  return structure + (' + ' + str(others) + ' other' + ('' if others == 1 else 's') if others else '')

def describe(variant):
  text = udn_sv.describe_variant(variant['variant'])
  if variant['actual_chromosome'] != variant['chromosome']:
    text = re.sub(r'(?<!\S)(chr)?' + re.escape(variant['chromosome']) + r':(?=\d)', variant['actual_chromosome'] + ':', text, count = 1, flags = re.IGNORECASE)

  return (variant['gene'] + ' ' if variant['gene'] else '') + text + ' [' + ', '.join(value or 'not set' for value in [variant['zygosity'], variant['origin'], str(udn_sv.name(variant['variant'].get('variantClassificationClinicalSite')) or '')]) + ']'

def is_repeat(variant):
  return str(udn_sv.name(variant.get('variantType')) or '').strip().lower() == 'repeat expansion' or bool(udn_sv.repeat_text.search(udn_sv.describe_variant(variant)))

def build_row(case, project_id, project_count, family):
  variants = case['variants']
  arm = get_arm(variants)
  svs = [variant for variant in variants if variant['kind'] == 'structural']
  structure = get_family_structure(family)
  reasons = list(case['reasons']) + ['possible miss: ' + miss for miss in case['misses']]
  reasons += case['undecidable']
  if not case['has_status'] and not any(status_of(diagnosis) for diagnosis in case['diagnoses']):
    reasons.append('the diagnosis has no status')
  if project_count > 1:
    reasons.append('the case has ' + str(project_count) + ' Mosaic projects')

  # A gene with a repeat expansion as well as another variant can't be fully found, as repeat
  # expansions are not in Mosaic. A second variant of any other kind needs checking
  others = [variant for variant in variants if variant['kind'] == 'other' and variant['gene'] in {value['gene'] for value in variants if value['kind'] != 'other'} - {''}]
  repeats = sorted({variant['gene'] for variant in others if is_repeat(variant['variant'])})
  unclear = sorted({variant['gene'] for variant in others} - set(repeats))
  if repeats:
    reasons.append(', '.join(repeats) + ' also has a repeat expansion, which is not in Mosaic')
  if unclear:
    reasons.append(', '.join(unclear) + ' also has a variant that could not be classified')
  if structure in ['no proband', 'proband not sequenced']:
    reasons.append(structure)
  if arm in ['other', 'none']:
    status = 'review' if case['misses'] else 'exclude'
  elif repeats or case['undecidable']:
    status = 'exclude'
  else:
    status = 'review' if reasons else 'include'

  return {'udn_id': case['udn_id'],
          'project_id': project_id,
          'arm': arm,
          'status': status,
          'review_reasons': '; '.join(dict.fromkeys(reasons)),
          'diagnoses': ' | '.join(str(diagnosis.get('diagnosisName') or '').strip() + ' [' + ', '.join(str(udn_sv.name(diagnosis.get(field)) or 'not set') for field in ['certainty', 'status']) + ']' for diagnosis in case['diagnoses']),
          'genes': ', '.join(dict.fromkeys(variant['gene'] for variant in variants if variant['gene'])),
          'inheritance': get_inheritance([variant for variant in variants if variant['kind'] != 'other'] or variants),
          'family_structure': structure,
          'sequenced_samples': family.get('sequenced', '') if family else '',
          'other_affected_sequenced': family.get('affected', '') if family else '',
          'structural_variants': ' | '.join(describe(variant) for variant in svs),
          'sv_types': ', '.join(dict.fromkeys(get_sv_type(variant) for variant in svs)),
          'sv_sizes': ', '.join(str(variant['size']) for variant in svs if variant['size']),
          'short_variants': ' | '.join(describe(variant) for variant in variants if variant['kind'] == 'short'),
          'other_variants': ' | '.join(describe(variant) for variant in variants if variant['kind'] == 'other'),
          'chromosome_corrections': '; '.join(dict.fromkeys(case['corrections'])),
          'notes': '; '.join(dict.fromkeys(case['notes']))}

# The type of a structural variant from its description, since the Gateway variantType is only SV or CNV
def get_sv_type(variant):
  text = udn_sv.describe_variant(variant['variant']) + ' ' + str(udn_sv.name(variant['variant'].get('effect')) or '')
  types = [sv_type for sv_type, pattern in [('DEL', r'\bdel|deletion|\ddel|\bloss\b'), ('DUP', r'\bdup|duplication|\ddup|\bgain\b|triplication'), ('INV', r'\binv|\dinv'), ('TRA', r'translocation|\bt\(\d'), ('INS', r'\bins|insertion|\d_\d+ins')] if re.search(pattern, text, re.IGNORECASE)]

  return '+'.join(types) or 'unknown'

def write_rows(rows, output):
  output_file = open(output, 'w', newline = '') if output else sys.stdout
  writer = csv.DictWriter(output_file, fieldnames = columns, delimiter = '\t', lineterminator = '\n')
  writer.writeheader()
  writer.writerows({column: ' '.join(str(value).split()) for column, value in row.items()} for row in rows)
  if output:
    output_file.close()

# The diagnostic variants of the cases that are not excluded, for the scripts that look for them in Mosaic and the
# vcf files (udn-release benchmark_check_mosaic.py): each with the corrected chromosome and the Gateway's record
def write_variants(cases, rows, output):
  variants = {case['udn_id']: case['variants'] for case in cases}
  path = re.sub(r'\.tsv$', '', output) + '_variants.json'
  with open(path, 'w') as output_file:
    json.dump([{'udn_id': row['udn_id'], 'project_id': row['project_id'], 'arm': row['arm'], 'status': row['status'],
                'variants': [{'kind': variant['kind'], 'gene': variant['gene'], 'source': variant['source'], 'chromosome': variant['actual_chromosome'], 'size': variant['size'],
                              'description': describe(variant), 'gateway': variant['variant']} for variant in variants[row['udn_id']] if variant['kind'] != 'other']}
               for row in rows if row['status'] != 'exclude'], output_file, indent = 1)

def write_summary(rows, participants):
  def write(*values):
    print(*values, sep = '', file = sys.stderr)

  failed = [udn_id for udn_id, participant in participants.items() if not udn_sv.body(participant, 'diagnoses') or not udn_sv.body(participant, 'genesandvariants')]
  write('')
  write('Participants checked: ', len(participants), ', solved: ', len({row['udn_id'] for row in rows}), ', without Gateway data: ', len(failed))
  write('')
  write('Cases'.ljust(12), *[status.rjust(10) for status in ['include', 'review', 'exclude', 'total']])
  for arm in arms:
    counts = [len({row['udn_id'] for row in rows if row['arm'] == arm and status in (row['status'], 'total')}) for status in ['include', 'review', 'exclude', 'total']]
    write(arm.ljust(12), *[str(count).rjust(10) for count in counts])
  for label, column in [('Family structure (include and review)', 'family_structure'), ('Inheritance (include and review)', 'inheritance')]:
    write('')
    write(label, ':')
    counts = collections.Counter((row['arm'], row[column] if ': ' not in row[column] else 'several genes') for row in rows if row['status'] != 'exclude')
    for (arm, value), count in sorted(counts.items(), key = lambda item: (arms.index(item[0][0]), -item[1])):
      write('  ', arm.ljust(10), str(count).rjust(5), '  ', value or 'no variant')
  write('')
  write('Possible misses to review: ', len({row['udn_id'] for row in rows if 'possible miss' in row['review_reasons']}))
  write('Cases with a corrected chromosome: ', len({row['udn_id'] for row in rows if row['chromosome_corrections']}))

# Input options
def parse_command_line():
  parser, groups = base_parser()

  # The Mosaic config is not needed when everything is in the cache
  for action in parser._actions:
    if action.dest == 'client_config':
      action.required = False

  groups.required.add_argument('--output_dir', '-d', required = True, metavar = 'string', help = 'The directory to save the raw responses in, or read them from with --use_cache. This can be shared with find_udn_sv_diagnoses.py')

  groups.optional.add_argument('--gateway_token', '-g', required = False, metavar = 'string', help = 'The UDN Gateway api token. Alternatively, set token in a [Gateway] section of the config file, or UDN_GATEWAY_TOKEN')
  groups.optional.add_argument('--use_cache', '-u', required = False, action = 'store_true', help = 'Use the Gateway responses saved in the output directory by a previous run, without downloading')
  groups.optional.add_argument('--threads', '-t', required = False, type = int, default = 8, metavar = 'integer', help = 'The number of parallel requests. Default: 8')
  groups.optional.add_argument('--min_sv_size', '-m', required = False, type = int, default = 50, metavar = 'integer', help = 'The minimum size in bp for a variant to be called structural. Default: 50')

  groups.optional.add_argument('--decisions', required = False, metavar = 'string', help = 'A tsv saying which other genetic findings explain a diagnosis. See the top of this script')

  groups.display.add_argument('--output', '-o', required = False, metavar = 'string', help = 'Write the cohort tsv to this file instead of stdout')

  args = parser.parse_args()
  if not args.use_cache and not args.client_config:
    parser.error('--client_config / -c is required unless --use_cache is set')

  return args

if __name__ == '__main__':
  main()
