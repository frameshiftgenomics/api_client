import configparser
import gzip
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail, warning

"""
Load a Mosaic demonstration case (built by demo_cases/build_demo_cases.py) into an existing trio
project. The case is FICTIONAL demo content layered on public 1000 Genomes genomes.

Stages
  setup          fabricated and unsequenced pedigree members, the pedigree graph (dates of birth, deaths),
                 the project VCF (as the vcf stage), sample HPO and MONDO terms, and the differential as
                 candidate diagnoses. Writes mosaic_ids.json into the case directory, which the later
                 stages read. No variants are uploaded.
  vcf            write the project VCF only (to rerun it with another seed or source VCF): every project
                 variant, the spike-in variants, and genotypes for every member, fabricated ones included.
                 Annotate it and run Exomiser on it before the attach stage.
  attach         upload the finished project VCF (--project_vcf) with a sample map covering all of its
                 samples, and wait for the upload job.
  conversations  the FABRICATED clinical-team conversations, posted through the API by each demo
                 persona with their own token (see demo_personas.py): the personas are added to the
                 project, then every conversation, comment and threaded reply is posted in timeline
                 order. Each conversation description starts with the fabricated-content statement.
                 Progress is recorded in mosaic_ids.json, so a rerun resumes where it stopped.
  resolve        site classifications, inheritance, CLIA status and dismissals on the spike-in
                 variants, the compound het pair, the final diagnosis (status, linked variants and HPO
                 terms), the differentials marked non-diagnostic, and sign-off: requested from the
                 laboratory director persona, who then signs off with their own token.

  Mosaic stamps everything with the time it is posted. Comments from more than a year before the
  load (case 08's 2022 review) are prefixed with their month so the timeline still reads correctly.

Project VCF
  The sequenced members' variants come from --sequenced_vcf, or are listed from the project with their
  genotypes. demo_cases/fabricate_relatives.py merges in the spike-in variants and simulates the
  fabricated relatives' genotypes by gene dropping through the pedigree (see that script). Population
  allele frequencies come from --af_annotation: a Mosaic annotation key when variants are listed from
  the project, or an INFO field of --sequenced_vcf. Written files, in the case directory:
  project_variants.vcf.gz (listed from Mosaic), project_spike_in.vcf.gz, project_pedigree.ped and
  project.vcf.gz (or --project_vcf).
"""

# GRCh38 chromosome lengths, for VCF contig lines
CHROM_LENGTHS = {
  '1': 248956422, '2': 242193529, '3': 198295559, '4': 190214555, '5': 181538259, '6': 170805979,
  '7': 159345973, '8': 145138636, '9': 138394717, '10': 133797422, '11': 135086622, '12': 133275309,
  '13': 114364328, '14': 107043718, '15': 101991189, '16': 90338345, '17': 83257441, '18': 80373285,
  '19': 58617616, '20': 64444167, '21': 46709983, '22': 50818468, 'X': 156040895, 'Y': 57227415, 'MT': 16569,
}
HPO_SEVERITIES = ['Mild', 'Moderate', 'Severe', 'Profound']

def main():
  args = parse_command_line()
  api_mosaic = init(args)

  case = read_json(os.path.join(args.case_dir, 'case.json'))
  ids_path = os.path.join(args.case_dir, 'mosaic_ids.json')
  ids = read_json(ids_path) if os.path.exists(ids_path) else {}
  if ids and str(ids.get('project_id')) != str(args.project_id):
    fail(f'{ids_path} belongs to project {ids.get("project_id")}, not {args.project_id}')

  try:
    project = api_mosaic.get_project(args.project_id)
  except Exception as e:
    fail('Failed to open project. Error was: ' + str(e))

  loader = Loader(api_mosaic, project, case, ids, args)
  print(f'Loading {case["id"]} into project {project.id} ({project.name}), stage {args.stage}' + (' [DRY RUN]' if args.dry_run else ''))
  print('This is FICTIONAL demonstration content.')

  if args.stage == 'setup':
    loader.resolve_members()
    loader.load_pedigree()
    loader.update_pedigree_graph()
    loader.write_project_vcf()
    loader.load_hpo_terms()
    loader.load_relative_terms()
    loader.create_candidate_diagnoses()
  elif args.stage == 'vcf':
    loader.resolve_members()
    loader.write_project_vcf()
  elif args.stage == 'attach':
    loader.resolve_members(after_setup = True)
    loader.attach_vcf()
    loader.find_spike_in_variant_ids(required = False)
  elif args.stage == 'conversations':
    loader.resolve_members(after_setup = True)
    loader.add_personas_to_project()
    loader.post_conversations()
  else:
    loader.resolve_members(after_setup = True)
    loader.find_spike_in_variant_ids(required = True)
    loader.annotate_variants()
    loader.create_compound_het()
    loader.resolve_diagnoses()
    loader.sign_off()

  if not args.dry_run:
    ids['project_id'] = project.id
    with open(ids_path, 'w') as handle:
      json.dump(ids, handle, indent = 2)
    print('Wrote ' + ids_path)

class Loader(object):
  def __init__(self, api_mosaic, project, case, ids, args):
    self.api = api_mosaic
    self.project = project
    self.case = case
    self.ids = ids
    self.args = args
    self.members = {m['sample']: dict(m) for m in case['members']}
    self.parents = {child: tuple(pair) for child, pair in case['parents'].items()}
    self.proband = case['proband']
    self.personas = read_personas(args.personas_file) if args.personas_file else {}

  # A Project acting as a demo persona, using their own API token
  def as_persona(self, key):
    if key not in self.personas or not self.personas[key].get('token'):
      fail(f'Demo persona {key} has no token in {self.args.personas_file}; run demo_personas.py --action tokens')
    if 'project' not in self.personas[key]:
      self.personas[key]['project'] = self.api.with_token(self.personas[key]['token']).get_project(self.project.id)
    return self.personas[key]['project']

  def persona_user_id(self, key):
    if key not in self.personas or not self.personas[key].get('user_id'):
      fail(f'Demo persona {key} has no user id in {self.args.personas_file}; run demo_personas.py --action tokens')
    return int(self.personas[key]['user_id'])

  # Give every persona at least the project member role, so they can post and sign off. New accounts
  # are made viewers of Mosaic's default projects at sign-up, so an existing role may need upgrading
  def add_personas_to_project(self):
    print('Demo personas')
    if not self.personas:
      fail('--personas_file is required for this stage')
    role_types = rows(self.api.get_role_types())
    member = [r['id'] for r in role_types if r.get('name') == 'PROJECT_MEMBER']
    if not member:
      fail('No PROJECT_MEMBER role type found')
    sufficient = {r['id'] for r in role_types if r.get('type', 'project') == 'project' and r.get('level') in ('member', 'admin', 'owner')}
    sufficient.add(member[0])
    names = {r['id']: r.get('name') for r in role_types}
    roles = {role['user_id']: role for role in self.project.get_roles()}
    for key in self.personas:
      user_id = self.persona_user_id(key)
      role = roles.get(user_id)
      if role is None:
        self.write(f'{key}: add as project member', self.project.post_project_role, user_id, member[0], disable_notification = 'true')
      elif role['role_type_id'] in sufficient:
        print(f'  {key}: already {names.get(role["role_type_id"], "a member")}')
      else:
        self.write(f'{key}: upgrade {names.get(role["role_type_id"], "role")} to project member', self.project.put_project_role, user_id, role['id'], member[0])

  # Every conversation, comment and reply, posted by its persona in timeline order
  def post_conversations(self):
    print('Conversations')
    case = self.case
    disclaimer = case['disclaimer']
    posted = self.ids.setdefault('conversations', {})
    events = []
    for index, conversation in enumerate(case['conversations']):
      start = conversation.get('at') or case['diagnosis_date']
      events.append((start, len(events), 'open', index, None, conversation))
      for c, comment in enumerate(conversation['comments']):
        events.append((comment['at'], len(events), 'comment', index, (c,), comment))
        for r, reply in enumerate(comment['replies']):
          events.append((reply['at'], len(events), 'reply', index, (c, r), reply))
    events.sort(key = lambda e: (e[0], e[1]))

    for at, _, kind, index, path, item in events:
      conversation = case['conversations'][index]
      state = posted.setdefault(str(index), {'comments': {}})
      label = conversation.get('title') or 'diagnosis thread'
      if kind == 'open':
        if state.get('id'):
          continue
        if conversation['type'] == 'diagnosis':
          diagnosis_id = self.ids['diagnoses'][self.ids['final_diagnosis'] if conversation['target'] == 'final' else conversation['target']]
          threads = rows(self.project.get_project_conversations(conversation_type = 'diagnosis', type_id = diagnosis_id))
          if not threads:
            fail(f'No conversation thread found for diagnosis {diagnosis_id}')
          thread = threads[0]
          description = disclaimer + ('\n\n' + thread['description'] if thread.get('description') else '')
          self.write(f'diagnosis thread {thread["id"]}: add the fabricated-content statement', self.project.put_project_conversation, thread['id'], description = description)
          state['id'] = thread['id']
        else:
          link = {}
          if conversation['type'] == 'variant':
            link['variant_id'] = self.ids['variants'][conversation['target']]
          elif conversation['type'] == 'sample':
            link['sample_id'] = self.sample_id(conversation['target'])
          created = self.write(f'{conversation["author"]}: start "{label}"', self.as_persona(conversation['author']).post_project_conversation,
                               conversation['title'], description = disclaimer + '\n\n' + conversation['description'], **link)
          state['id'] = created['id'] if created else None
        self.save_ids()
        continue

      key = '.'.join(str(p) for p in path)
      if key in state['comments']:
        continue
      text = dated(item['text'], at)
      persona = self.as_persona(item['author'])
      if kind == 'comment':
        created = self.write(f'{item["author"]}: comment in "{label}"', persona.post_conversation_comment, state.get('id'), text)
      else:
        parent = state['comments'].get(str(path[0]))
        created = self.write(f'{item["author"]}: reply in "{label}"', persona.post_comment_reply, state.get('id'), parent, text)
      if created:
        state['comments'][key] = created['id']
        self.save_ids()
    print(f'  {len(case["conversations"])} conversations, {sum(1 for e in events if e[2] != "open")} comments and replies')

  def save_ids(self):
    if self.args.dry_run:
      return
    self.ids['project_id'] = self.project.id
    with open(os.path.join(self.args.case_dir, 'mosaic_ids.json'), 'w') as handle:
      json.dump(self.ids, handle, indent = 2)

  # Run a write, or describe it in a dry run
  def write(self, action, function, *fn_args, **fn_kwargs):
    if self.args.dry_run:
      print('  [dry run] ' + action)
      return None
    try:
      return function(*fn_args, **fn_kwargs)
    except Exception as e:
      fail(f'{action} failed. Error was: {e}')

  def sample_ids(self):
    return {sample['name']: sample['id'] for sample in self.project.get_samples()}

  def sample_id(self, name):
    name = self.ids.get('renamed', {}).get(name, name)
    return self.ids['samples'][name]

  # Match case members to project samples. A member with fabricate_as (the STU sibling) is
  # used if the project has it, and otherwise replaced by a fabricated sibling of that name
  def resolve_members(self, after_setup = False):
    print('Samples')
    existing = self.sample_ids()
    renamed = self.ids.get('renamed', {})
    for name, member in list(self.members.items()):
      if member.get('fabricate_as') and name not in existing and (not after_setup or name in renamed):
        new_name = member['fabricate_as']
        renamed[name] = new_name
        member = dict(member, sample = new_name, kind = 'fabricated')
        del self.members[name]
        self.members[new_name] = member
        self.parents = {renamed.get(c, c): tuple(renamed.get(p, p) for p in pair) for c, pair in self.parents.items()}
        print(f'  {name} is not in the project: it will be a fabricated sibling, {new_name}')
    self.ids['renamed'] = renamed

    missing = [n for n, m in self.members.items() if m['kind'] == 'sequenced' and n not in existing]
    if missing:
      fail('These sequenced samples are not in the project: ' + ', '.join(missing) + '. Project samples: ' + ', '.join(sorted(existing)))
    if after_setup:
      absent = [n for n in self.members if n not in existing]
      if absent:
        fail('Run the setup stage first; missing samples: ' + ', '.join(absent))
    self.ids['samples'] = {n: existing[n] for n in self.members if n in existing}
    for name, member in self.members.items():
      print(f'  {name:14} {member["role"]:28} {member["kind"]:12} ' + (f'id {existing[name]}' if name in existing else 'to be created'))

  def rename(self, name):
    return self.ids.get('renamed', {}).get(name, name)

  # Upload a PED covering the whole family; Mosaic creates the fabricated and unsequenced samples
  def load_pedigree(self):
    print('Pedigree')
    kindred_name = self.case['id']
    proband_id = self.sample_ids().get(self.proband)
    for kindred in self.project.get_project_pedigrees() or []:
      if any(sample['id'] == proband_id for sample in kindred.get('samples') or []):
        kindred_name = kindred['kindred_name'] or kindred_name
    ped_path = self.temp_file('.ped', '\n'.join(self.ped_lines(kindred_name)) + '\n')
    print(f'  kindred "{kindred_name}", {len(self.members)} members')
    self.write(f'upload PED ({len(self.members)} members, create_new_samples)', self.project.post_upload_pedigree, file_path = ped_path, create_new_samples = True)
    if not self.args.dry_run:
      existing = self.sample_ids()
      missing = [n for n in self.members if n not in existing]
      if missing:
        fail('PED upload did not create: ' + ', '.join(missing))
      self.ids['samples'] = {n: existing[n] for n in self.members}

  def ped_lines(self, kindred_name):
    lines = ['#Kindred_ID\tSample_ID\tPaternal_ID\tMaternal_ID\tSex\tAffection_status']
    for name, member in self.members.items():
      father, mother = self.parents.get(name, ('0', '0'))
      lines.append('\t'.join([kindred_name, name, father, mother, str(member['sex']), str(member['affected'])]))
    return lines

  # Dates of birth and death, evaluated flags and the proband, via the pedigree graph
  def update_pedigree_graph(self):
    print('Pedigree graph')
    if self.args.dry_run and not all(n in self.ids.get('samples', {}) for n in self.members):
      print('  [dry run] set dates of birth, deceased members and proband once the samples exist')
      return
    proband_id = self.sample_id(self.proband)
    kindred_id = None
    for kindred in self.project.get_project_pedigrees() or []:
      if any(sample['id'] == proband_id for sample in kindred.get('samples') or []):
        kindred_id = kindred['kindred_id']
    if kindred_id is None:
      fail('Could not find the kindred holding the proband')
    self.ids['kindred_id'] = kindred_id
    graph = self.project.get_pedigree_graph(kindred_id)
    by_id = {self.ids['samples'][n]: m for n, m in self.members.items()}
    hpo_samples = {self.rename(t['sample']) for t in self.case['hpo']}

    member_keys = ['sex', 'affection_status', 'dob', 'is_deceased', 'date_of_death', 'cause_of_death', 'pregnancy_status',
                   'gestational_age', 'evaluated', 'adoption', 'offspring']
    members = []
    for current in graph['members']:
      entry = {key: current[key] for key in member_keys if current.get(key) is not None}
      entry['sample_id'] = current['sample_id']
      if current.get('paternal_id'):
        entry['paternal'] = current['paternal_id']
      if current.get('maternal_id'):
        entry['maternal'] = current['maternal_id']
      member = by_id.get(current['sample_id'])
      if member:
        entry['dob'] = member['dob']
        entry['evaluated'] = member['kind'] != 'unsequenced' or member['sample'] in hpo_samples
        if member.get('deceased'):
          entry['is_deceased'] = True
          entry['date_of_death'] = member['deceased']['date_of_death']
          entry['cause_of_death'] = member['deceased']['cause_of_death']
      members.append(entry)

    payload = dict(
      members = members,
      unions = [{k: u[k] for k in ('partner1', 'partner2', 'status', 'consanguineous') if k in u} for u in graph.get('unions') or [] if 'partner1' in u],
      twin_sets = [{k: t[k] for k in ('key', 'zygosity') if k in t} for t in graph.get('twin_sets') or [] if 'key' in t],
      condition_statuses = [condition_status(s) for s in graph.get('condition_statuses') or []],
      proband_sample_id = proband_id,
      updated_at = (graph.get('kindred') or {}).get('updated_at'),
    )
    self.write(f'update pedigree graph for kindred {kindred_id} ({len(members)} members)', self.project.put_pedigree_graph, kindred_id, payload)

  # One VCF for the whole project, written by demo_cases/fabricate_relatives.py: the sequenced
  # members' variants (from --sequenced_vcf, or listed from the project), the spike-in variants, and
  # simulated genotypes for the fabricated members at every record. Nothing is uploaded: annotate the
  # VCF, run Exomiser on it, then load it with the attach stage
  def write_project_vcf(self):
    print('Project VCF')
    script = self.args.fabricate_script or os.path.join(os.path.dirname(os.path.abspath(self.args.case_dir)), 'fabricate_relatives.py')
    if not os.path.exists(script):
      fail(f'{script} not found; give its path with --fabricate_script')
    sequenced = [n for n, m in self.members.items() if m['kind'] == 'sequenced']
    fabricated = [n for n, m in self.members.items() if m['kind'] == 'fabricated']
    af_field = self.args.af_annotation
    if self.args.sequenced_vcf:
      sequenced_vcf = self.args.sequenced_vcf
      print(f'  sequenced members\' variants from {sequenced_vcf}')
    else:
      sequenced_vcf = self.write_project_variants(sequenced)
      af_field = 'POP_AF' if self.args.af_annotation else None
    spike_vcf = self.write_spike_ins()
    ped = os.path.join(self.args.case_dir, 'project_pedigree.ped')
    with open(ped, 'w') as handle:
      handle.write('\n'.join(self.ped_lines(self.case['id'])) + '\n')

    output = self.project_vcf_path()
    command = [sys.executable, script, '--trio_vcf', sequenced_vcf, '--spike_vcf', spike_vcf, '--ped', ped, '--output', output,
               '--seed', str(self.args.seed), '--default_af', str(self.args.default_af)]
    if fabricated:
      command += ['--fabricated', ','.join(fabricated)]
    if af_field:
      command += ['--af_field', af_field]
    print('  ' + ' '.join(command), flush = True)
    if subprocess.run(command).returncode != 0:
      fail(f'{os.path.basename(script)} failed; see its errors above')
    print(f'  annotate {output}, run Exomiser on it, then load it with --stage attach')

  def project_vcf_path(self):
    return self.args.project_vcf or os.path.join(self.args.case_dir, 'project.vcf.gz')

  # Every project variant, with the sequenced members' genotypes, as the VCF to simulate from
  def write_project_variants(self, sequenced):
    ids = {name: self.sample_id(name) for name in sequenced}
    records, af_found = [], 0
    for v in self.fetch_project_variants():
      het, hom = set(v.get('het_sample_ids') or []), set(v.get('hom_sample_ids') or [])
      gts = ['1/1' if ids[n] in hom else '0/1' if ids[n] in het else '0/0' for n in sequenced]
      af = self.population_af(v)
      af_found += af is not None
      records.append((chrom_name(v['chr']), v['r_start'], v['ref'], v['alt'], gts, None if af is None else f'POP_AF={af}'))
    print(f'  {len(records)} project variants, with genotypes for ' + ', '.join(sequenced))
    if self.args.af_annotation and af_found == 0:
      warning(f'no values found for annotation "{self.args.af_annotation}"; --default_af is used throughout')
    return self.write_vcf('project_variants.vcf.gz', sequenced, records)

  # All project variants, with het/hom sample ids and (optionally) the AF annotation
  def fetch_project_variants(self):
    listed = self.list_project_variants()
    by_id = {}
    batch = self.args.batch_size
    for start in range(0, len(listed), batch):
      positions = [{'chr': v['chr'], 'start': v['r_start']} for v in listed[start:start + batch]]
      response = self.project.post_variants_by_positions(positions, include_genotype_data = True, include_annotation_data = bool(self.args.af_annotation))
      for variant in response or []:
        by_id[variant['id']] = variant
      print(f'  fetched genotypes for {min(start + batch, len(listed))} of {len(listed)} variants', end = '\r')
    print()
    return list(by_id.values())

  # Page through the project's variants, reporting each page so a slow listing can be told apart
  # from a stalled request
  def list_project_variants(self, limit = 100):
    listed, began = [], time.time()
    print('  listing project variants...', end = '\r')
    for variant in self.api.get_paged_route_iter(f'projects/{self.project.id}/variants/list', params = {'limit': limit}):
      listed.append(variant)
      if len(listed) % limit == 0:
        print(f'  listed {len(listed)} project variants ({time.time() - began:.0f}s)', end = '\r')
    print(f'  listed {len(listed)} project variants ({time.time() - began:.0f}s)')
    return listed

  # The population allele frequency from --af_annotation (uid@version, or its prefix), if present
  def population_af(self, variant):
    if not self.args.af_annotation:
      return None
    for key, value in variant.items():
      if key == self.args.af_annotation or key.startswith(self.args.af_annotation):
        try:
          return float(value)
        except (TypeError, ValueError):
          return None
    return None

  # The spike-in variants with genotypes for every genotyped member, under their project names
  def write_spike_ins(self):
    names = [self.rename(n) for n in [m['sample'] for m in self.case['members'] if m['kind'] != 'unsequenced']]
    original = {self.rename(m['sample']): m['sample'] for m in self.case['members']}
    records = []
    for key, variant in self.case['variants'].items():
      records.append((variant['chrom'], variant['pos'], variant['ref'], variant['alt'],
                      [variant['genotypes'][original[n]].replace('|', '/') for n in names],
                      f'CLNVID={variant["clinvar"]};DEMO_KEY={key}'))
      print(f'  spike-in {key:14} {variant["chrom"]}:{variant["pos"]} {variant["ref"]}>{variant["alt"]}')
    return self.write_vcf('project_spike_in.vcf.gz', names, records)

  def write_vcf(self, filename, names, records):
    header = ['##fileformat=VCFv4.2', '##source=mosaic_demo_case_loader (FABRICATED DEMO DATA)']
    header += [f'##contig=<ID={c},length={CHROM_LENGTHS[c]}>' for c in CHROM_LENGTHS if c != 'MT']
    header += ['##INFO=<ID=CLNVID,Number=1,Type=Integer,Description="ClinVar variation id">',
               '##INFO=<ID=DEMO_KEY,Number=1,Type=String,Description="Demo case variant key">',
               '##INFO=<ID=POP_AF,Number=A,Type=Float,Description="Population allele frequency from the Mosaic annotation given by --af_annotation">',
               '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
               '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t' + '\t'.join(names)]
    order = {c: i for i, c in enumerate(CHROM_LENGTHS)}
    records = [(bare_chrom(chrom),) + tuple(rest) for chrom, *rest in records]
    lines = [f'{chrom}\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\t{info or "."}\tGT\t' + '\t'.join(gts)
             for chrom, pos, ref, alt, gts, info in sorted(records, key = lambda r: (order.get(r[0], 99), r[1]))]
    path = os.path.join(self.args.case_dir, filename)
    with gzip.open(path, 'wt') as handle:
      handle.write('\n'.join(header + lines) + '\n')
    print(f'  wrote {path}')
    return path

  # Load the finished project VCF (annotated, after Exomiser) with genotypes for every member it holds
  def attach_vcf(self):
    print('Attach project VCF')
    path = self.project_vcf_path()
    names = vcf_samples(path)
    unknown = [n for n in names if n not in self.ids['samples']]
    if unknown:
      fail(f'{path} has samples that are not in the project: ' + ', '.join(unknown))
    self.upload_vcf(path, names, f'{os.path.basename(path)}')

  def upload_vcf(self, path, names, description):
    sample_map = self.temp_file('.txt', ''.join(f'{self.sample_id(n)}:{n}\n' for n in names))
    response = self.write(f'upload {description} (no-validation, sample map of {len(names)} samples)', self.project.post_variant_file,
                          path, sample_map = sample_map, upload_type = 'no-validation', disable_successful_notification = 'true')
    if response and response.get('redis_job_id'):
      self.wait_for_job(response['redis_job_id'])

  def wait_for_job(self, job_id):
    for _ in range(self.args.job_timeout // 10):
      try:
        status = self.api.get_job_status(job_id).get('status')
      except Exception as e:
        warning(f'could not read job {job_id} status: {e}')
        return
      if status == 'completed':
        print(f'  job {job_id} completed')
        return
      if status == 'failed':
        fail(f'variant upload job {job_id} failed')
      time.sleep(10)
    warning(f'job {job_id} still running after {self.args.job_timeout}s; continuing')

  def load_hpo_terms(self):
    print('HPO terms')
    for term in self.case['hpo']:
      name = self.rename(term['sample'])
      description = f'{name}: {term["hpo_id"]} {term["label"]} [{term["status"]}' + (f', {term["severity"]}, onset {term["onset_age"]}' if term['severity'] else '') + ']'
      if name not in self.ids.get('samples', {}):
        print('  [dry run] ' + description)
        continue
      self.write(description, self.project.post_sample_hpo_term, self.sample_id(name), term['hpo_id'], status = term['status'],
                 severity = term['severity'], onset_age = term['onset_age'], onset_hpo_id = term['onset_hpo_id'])
    print(f'  {len(self.case["hpo"])} terms')

  # Disease terms on relatives; a secondary finding becomes a carrier term plus a carrier diagnosis
  def load_relative_terms(self):
    print('Relative disease terms')
    for term in self.case['relative_terms']:
      name = self.rename(term['sample'])
      if name not in self.ids.get('samples', {}):
        print(f'  [dry run] {name}: {term["mondo_id"]} [{term["status"]}]')
        continue
      status = 'carrier' if term['status'] == 'secondary finding' else term['status']
      self.write(f'{name}: {term["mondo_id"]} [{status}]', self.project.post_sample_mondo_term, self.sample_id(name), term['mondo_id'], status = status)
      if term['status'] == 'secondary finding':
        mondo = self.mondo_term_ids([term['mondo_id']])
        self.write(f'{name}: secondary-finding diagnosis', self.project.post_diagnosis, self.sample_id(name), 'carrier', 'certain', 'molecular',
                   name = term.get('note') or 'Secondary finding', mondo_term_id = mondo.get(term['mondo_id']))

  def mondo_term_ids(self, mondo_ids):
    return {t['mondo_id']: t['id'] for t in self.api.get_mondo_terms(mondo_ids)}

  # Every disease in the differential, starting as a clinical candidate
  def create_candidate_diagnoses(self):
    print('Candidate diagnoses')
    if self.proband not in self.ids.get('samples', {}):
      print('  [dry run] create once samples are known')
      return
    proband_id = self.sample_id(self.proband)
    mondo = self.mondo_term_ids([d['mondo_id'] for d in self.case['diagnoses']])
    existing = {d.get('mondo_term_id'): d['id'] for d in (self.project.get_diagnoses(proband_id) or {}).get('data', [])}
    self.ids.setdefault('diagnoses', {})
    for diagnosis in self.case['diagnoses']:
      term_id = mondo.get(diagnosis['mondo_id'])
      if term_id is None:
        warning(f'{diagnosis["mondo_id"]} ({diagnosis["label"]}) is not in this Mosaic instance; skipped')
        continue
      if term_id in existing:
        self.ids['diagnoses'][diagnosis['omim']] = existing[term_id]
        print(f'  exists: {diagnosis["label"]}')
        continue
      created = self.write(f'candidate: {diagnosis["label"]} ({diagnosis["gene"]})', self.project.post_diagnosis, proband_id, 'uncertain', 'candidate', 'clinical', mondo_term_id = term_id)
      if created:
        self.ids['diagnoses'][diagnosis['omim']] = created['id']
    final = [d for d in self.case['diagnoses'] if d['role'] == 'final'][0]
    self.ids['final_diagnosis'] = final['omim']

  def find_spike_in_variant_ids(self, required):
    print('Spike-in variant ids')
    positions = [{'chr': chrom_name(v['chrom'])[3:], 'start': v['pos']} for v in self.case['variants'].values()]
    found = {}
    for variant in self.project.post_variants_by_positions(positions) or []:
      for key, spike in self.case['variants'].items():
        if (chrom_name(variant['chr']), variant['r_start'], variant['ref'], variant['alt']) == (spike['chrom'], spike['pos'], spike['ref'], spike['alt']):
          found[key] = variant['id']
    self.ids['variants'] = found
    for key in self.case['variants']:
      print(f'  {key:14} ' + (f'variant id {found[key]}' if key in found else 'not found'))
    missing = [k for k in self.case['variants'] if k not in found]
    if missing and required:
      fail('Spike-in variants not in the project yet: ' + ', '.join(missing))

  # Site classification, inheritance, CLIA status and dismissals
  def annotate_variants(self):
    print('Variant review')
    proband_id = self.sample_id(self.proband)
    reasons = self.api.get_variant_review_reasons() or []
    reasons = reasons.get('data', reasons) if isinstance(reasons, dict) else reasons
    for key, variant in self.case['variants'].items():
      vid = self.ids['variants'][key]
      actions = variant['actions']
      self.write(f'{key}: site classification {actions["classification"]}', self.project.put_variant_site_classification, vid, actions['classification'],
                 discordance_note = actions.get('discordance_note'))
      self.write(f'{key}: inheritance {actions["inheritance"]}', self.project.put_variant_inheritance, proband_id, vid, actions['inheritance'])
      if actions.get('clia'):
        self.write(f'{key}: CLIA {actions["clia"]}', self.project.put_variant_clia_validation, proband_id, vid, actions['clia'])
      if actions.get('dismiss'):
        reason, other = pick_reason(reasons, actions['dismiss'])
        if reason is None:
          warning(f'{key}: no matching or "Other" dismissal reason found; not dismissed')
          continue
        self.write(f'{key}: dismiss ({"Other: " + actions["dismiss_note"] if other else reason.get("name") or reason.get("label") or reason["id"]})', self.project.put_variant_review, proband_id, vid, reason['id'],
                   other_reason = actions['dismiss_note'] if other else None)

  def create_compound_het(self):
    pair = self.case['resolution'].get('compound_het')
    if not pair:
      return
    print('Compound het')
    proband_id = self.sample_id(self.proband)
    a, b = (self.ids['variants'][k] for k in pair)
    listed = self.project.get_compound_hets(proband_id) or []
    listed = listed.get('data', listed) if isinstance(listed, dict) else listed
    for existing in listed:
      if {existing.get('variant_id_a'), existing.get('variant_id_b')} == {a, b}:
        self.ids['compound_het_id'] = existing['id']
        print(f'  exists: {existing["id"]}')
        return
    created = self.write(f'compound het {pair[0]} + {pair[1]} (trio_genome)', self.project.post_compound_het, proband_id, a, b, phase = 'trio_genome')
    if created:
      self.ids['compound_het_id'] = created['id']

  def resolve_diagnoses(self):
    print('Diagnoses')
    proband_id = self.sample_id(self.proband)
    resolution = self.case['resolution']
    final_id = self.ids['diagnoses'][self.ids['final_diagnosis']]
    causal = [k for k, v in self.case['variants'].items() if v['role'].startswith('Causal')]
    self.write('final diagnosis: diagnostic / certain / molecular', self.project.put_diagnosis, proband_id, final_id, status = 'diagnostic',
               certainty = 'certain', diagnosis_type = 'molecular', name = resolution.get('final_name'))
    self.write('link causal variants: ' + ', '.join(causal), self.project.post_diagnosis_variants, proband_id, final_id, [self.ids['variants'][k] for k in causal])
    if resolution.get('compound_het') and self.ids.get('compound_het_id'):
      self.write('compound het: diagnostic', self.project.put_diagnosis_compound_het_status, proband_id, final_id, self.ids['compound_het_id'], 'diagnostic')
    else:
      for key in causal:
        self.write(f'{key}: diagnostic', self.project.put_diagnosis_variant_status, proband_id, final_id, self.ids['variants'][key], 'diagnostic')
    hpo_ids = {t['hpo_id']: t['id'] for t in self.api.get_hpo_terms(self.case['hpo_for_final'])}
    self.write(f'link {len(hpo_ids)} HPO terms', self.project.post_diagnosis_hpo_terms, proband_id, final_id, list(hpo_ids.values()))
    for omim, diagnosis_id in self.ids['diagnoses'].items():
      if omim != self.ids['final_diagnosis']:
        self.write(f'{omim}: non_diagnostic', self.project.put_diagnosis, proband_id, diagnosis_id, status = 'non_diagnostic')

  # Request sign-off from the laboratory director persona, who then signs off with their own token
  def sign_off(self):
    signoff = self.case['resolution'].get('signoff')
    if not signoff:
      return
    print('Sign-off')
    key = signoff['requested_from']
    if key not in self.personas:
      warning(f'demo persona {key} not in --personas_file; sign-off skipped')
      return
    proband_id = self.sample_id(self.proband)
    final_id = self.ids['diagnoses'][self.ids['final_diagnosis']]
    self.write(f'request sign-off from {key}', self.project.post_diagnosis_workflow, proband_id, final_id, 'request_sign_off',
               user_id = self.persona_user_id(key), note = 'Evidence, segregation and dismissed candidates reviewed. Please sign off.')
    self.write(f'{key}: sign off ({signoff["method"]})', self.as_persona(key).post_diagnosis_workflow, proband_id, final_id, 'sign_off',
               sign_off_method = signoff['method'], note = 'Signed off. (Demo persona; fabricated demo content.)')

  def temp_file(self, suffix, content):
    handle = tempfile.NamedTemporaryFile('w', suffix = suffix, delete = False)
    handle.write(content)
    handle.close()
    return handle.name

# Prefix comments dated more than a year before the load with their month, since Mosaic stamps
# every comment with the time it is posted
def dated(text, at):
  when = datetime.strptime(at, '%Y-%m-%d %H:%M')
  if (datetime.now() - when).days > 365:
    return f'[{when.strftime("%B %Y")}] {text}'
  return text

# List endpoints return either a list or {count, data}
def rows(response):
  if isinstance(response, dict):
    return response.get('data', [])
  return response or []

def read_personas(path):
  if not os.path.exists(path):
    fail('Personas file not found: ' + path)
  store = configparser.ConfigParser(interpolation = None)
  store.read(path)
  return {key: dict(store[key]) for key in store.sections()}

# Contig names in VCFs are written without a chr prefix (1, X, MT)
def bare_chrom(chrom):
  chrom = str(chrom)
  chrom = chrom[3:] if chrom.lower().startswith('chr') else chrom
  return 'MT' if chrom.upper() in ('M', 'MT') else chrom

def chrom_name(chrom):
  chrom = str(chrom)
  return chrom if chrom.startswith('chr') else 'chr' + chrom

def condition_status(status):
  out = {'member': status.get('sample_id', status.get('member'))}
  for key in ('hpo_term_id', 'mondo_term_id', 'status', 'severity', 'onset_age', 'onset_hpo_id'):
    if status.get(key) is not None:
      out[key] = status[key]
  return out

# Pick the dismissal reason whose text contains the hint (e.g. "inherit" for "Inheritance pattern
# doesn't fit"), falling back to Other with the case's note as free text. Never guesses another reason
def pick_reason(reasons, hint):
  label = lambda r: ' '.join(str(v) for k, v in r.items() if isinstance(v, str)).lower()
  for reason in reasons:
    if hint.lower() in label(reason):
      return reason, False
  for reason in reasons:
    if 'other' in label(reason):
      return reason, True
  return None, False

def vcf_samples(path):
  if not os.path.exists(path):
    fail('File not found: ' + path)
  with (gzip.open(path, 'rt') if path.endswith('.gz') else open(path)) as handle:
    for line in handle:
      if line.startswith('#CHROM'):
        return line.rstrip('\n').split('\t')[9:]
  fail(f'{path} has no #CHROM line')

def read_json(path):
  if not os.path.exists(path):
    fail('File not found: ' + path)
  with open(path) as handle:
    return json.load(handle)

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The Mosaic trio project to load the case into')
  groups.required.add_argument('--case_dir', '-d', required = True, metavar = 'string', help = 'The case directory built by build_demo_cases.py (holds case.json)')
  groups.required.add_argument('--stage', '-s', required = True, metavar = 'string', choices = ['setup', 'vcf', 'attach', 'conversations', 'resolve'], help = 'setup, vcf, attach, conversations or resolve')
  groups.optional.add_argument('--personas_file', '-pf', required = False, metavar = 'string', help = 'The demo persona secrets file written by demo_personas.py (needed for the conversations and resolve stages)')

  groups.optional.add_argument('--sequenced_vcf', '-sv', required = False, metavar = 'string', help = 'VCF of the sequenced members to build the project VCF from (samples named as in the project). Default: list the project\'s variants from Mosaic')
  groups.optional.add_argument('--project_vcf', '-pv', required = False, metavar = 'string', help = 'The project VCF written by the setup and vcf stages, and uploaded by the attach stage. Default: project.vcf.gz in the case directory')
  groups.optional.add_argument('--fabricate_script', '-fs', required = False, metavar = 'string', help = 'Path to fabricate_relatives.py. Default: the directory above the case directory')
  groups.optional.add_argument('--af_annotation', '-af', required = False, metavar = 'string', help = 'Population allele frequency for alleles fabricated relatives get from outside the trio: a Mosaic annotation key (uid@version, or its prefix), or an INFO field of --sequenced_vcf (fabricate_relatives.py picks one if not given)')
  groups.optional.add_argument('--default_af', '-da', required = False, type = float, default = 0.001, metavar = 'float', help = 'Allele frequency used when there is no annotated value. Default: 0.001')
  groups.optional.add_argument('--seed', '-sd', required = False, type = int, default = 1, metavar = 'integer', help = 'Random seed for the genotype simulation. Default: 1')
  groups.optional.add_argument('--batch_size', '-b', required = False, type = int, default = 200, metavar = 'integer', help = 'Positions per variant lookup request. Default: 200')
  groups.optional.add_argument('--job_timeout', '-t', required = False, type = int, default = 1800, metavar = 'integer', help = 'Seconds to wait for each variant upload job. Default: 1800')
  groups.display.add_argument('--dry_run', '-n', required = False, action = 'store_true', help = 'Read from Mosaic and report every change without making any')

  return parser.parse_args()

if __name__ == "__main__":
  main()
