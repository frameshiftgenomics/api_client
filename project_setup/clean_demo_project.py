import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail, warning

"""
Clear the interpretation content from a project before loading a demo case into it, so nothing
left over distracts from the demo. Samples, variants, genotypes, the pedigree structure, sample and
project attributes, and annotations are all kept.

Without --execute the script only reports what it would remove.

Content types (all removed unless --only or --keep says otherwise):
  diagnoses             every diagnosis on every sample (their conversation threads go with them)
  compound_hets         compound het pairs
  site_classifications  site variant classifications
  inheritance           manually entered variant inheritance
  clia                  variant CLIA statuses
  dismissals            variant dismissals (not relevant reviews)
  hpo_terms             sample HPO terms
  mondo_terms           sample MONDO terms
  pedigree_conditions   conditions tracked on the pedigree chart
  conversations         general, sample and variant conversations
"""

CONTENT = ['diagnoses', 'compound_hets', 'site_classifications', 'inheritance', 'clia', 'dismissals',
           'hpo_terms', 'mondo_terms', 'pedigree_conditions', 'conversations']

def main():

  # Parse the command line and open the Mosaic endpoints
  args = parse_command_line()
  api_mosaic = init(args)

  # Work out which content to remove
  selected = split_list(args.only) if args.only else list(CONTENT)
  for content in selected + split_list(args.keep):
    if content not in CONTENT:
      fail(f'Unknown content type "{content}". Allowed: {", ".join(CONTENT)}')
  selected = [content for content in selected if content not in split_list(args.keep)]

  try:
    project = api_mosaic.get_project(args.project_id)
  except Exception as e:
    fail('Failed to open project. Error was: ' + str(e))

  samples = {sample['id']: sample['name'] for sample in project.get_samples()}
  print(f'Project {project.id} ({project.name}): {len(samples)} samples')
  print('Removing: ' + ', '.join(selected) + ('' if args.execute else '  [REPORT ONLY: rerun with --execute to remove]'))

  cleaner = Cleaner(api_mosaic, project, samples, args.execute)
  for content in CONTENT:
    if content in selected:
      getattr(cleaner, content)()

  print('Removed' if args.execute else 'Would remove', 'in total:', cleaner.total)

class Cleaner(object):
  def __init__(self, api_mosaic, project, samples, execute):
    self.api = api_mosaic
    self.project = project
    self.samples = samples
    self.execute = execute
    self.total = 0

  # Delete one item, or report it when not executing
  def remove(self, description, function, *fn_args):
    self.total += 1
    if not self.execute:
      print('  would remove ' + description)
      return
    try:
      function(*fn_args)
      print('  removed ' + description)
    except Exception as e:
      warning(f'failed to remove {description}: {e}')

  def sample_name(self, sample_id):
    return self.samples.get(sample_id, f'sample {sample_id}')

  def diagnoses(self):
    print('Diagnoses')
    for sample_id in self.samples:
      for diagnosis in self.api.get_paged_route_iter(f'projects/{self.project.id}/samples/{sample_id}/diagnoses'):
        self.remove(f'{self.sample_name(sample_id)}: diagnosis "{diagnosis.get("name")}" ({diagnosis.get("status")})',
                    self.project.delete_diagnosis, sample_id, diagnosis['id'])

  def compound_hets(self):
    print('Compound hets')
    for sample_id in self.samples:
      for pair in rows(self.project.get_compound_hets(sample_id)):
        self.remove(f'{self.sample_name(sample_id)}: compound het {pair.get("variant_id_a")} + {pair.get("variant_id_b")}',
                    self.project.delete_compound_het, sample_id, pair['id'])

  def site_classifications(self):
    print('Site classifications')
    for row in rows(self.project.get_variant_site_classifications()):
      self.remove(f'variant {row["variant_id"]}: {row.get("classification")}', self.project.delete_variant_site_classification, row['variant_id'])

  def inheritance(self):
    print('Variant inheritance')
    for row in rows(self.project.get_variant_inheritance()):
      self.remove(f'{self.sample_name(row["sample_id"])}: variant {row["variant_id"]} {row.get("inheritance")}',
                  self.project.delete_variant_inheritance, row['sample_id'], row['variant_id'])

  def clia(self):
    print('CLIA statuses')
    for row in rows(self.project.get_variant_clia_validations()):
      self.remove(f'{self.sample_name(row["sample_id"])}: variant {row["variant_id"]} {row.get("clia_status")}',
                  self.project.delete_variant_clia_validation, row['sample_id'], row['variant_id'])

  def dismissals(self):
    print('Variant dismissals')
    for row in rows(self.project.get_variant_reviews()):
      self.remove(f'{self.sample_name(row["sample_id"])}: variant {row["variant_id"]} dismissed',
                  self.project.delete_variant_review, row['sample_id'], row['variant_id'])

  def hpo_terms(self):
    print('Sample HPO terms')
    for sample_id in self.samples:
      for term in rows(self.project.get_sample_hpo_terms(sample_id)):
        self.remove(f'{self.sample_name(sample_id)}: {term.get("hpo_id")} {term.get("label")}', self.project.delete_sample_hpo_term, sample_id, term['id'])

  def mondo_terms(self):
    print('Sample MONDO terms')
    for sample_id in self.samples:
      for term in rows(self.project.get_sample_mondo_terms(sample_id)):
        self.remove(f'{self.sample_name(sample_id)}: {term.get("mondo_id")} {term.get("label")}', self.project.delete_sample_mondo_term, sample_id, term['id'])

  def pedigree_conditions(self):
    print('Tracked pedigree conditions')
    for condition in rows(self.project.get_pedigree_conditions()):
      term = condition.get('hpo_term') or condition.get('mondo_term') or {}
      self.remove(f'condition {condition.get("code") or ""} {term.get("label") or condition["id"]}', self.project.delete_pedigree_condition, condition['id'])

  # Diagnosis threads go with their diagnoses, so only the other conversations are listed here
  def conversations(self):
    print('Conversations')
    for conversation in rows(self.project.get_project_conversations()):
      if conversation.get('diagnosis_id'):
        continue
      attached = 'variant' if conversation.get('variant_id') else 'sample' if conversation.get('sample_id') else 'general'
      self.remove(f'{attached} conversation "{conversation.get("title")}"', self.project.delete_project_conversation, conversation['id'])

# List endpoints return either a list or {count, data}
def rows(response):
  if isinstance(response, dict):
    return response.get('data', [])
  return response or []

def split_list(value):
  return [item.strip() for item in value.split(',') if item.strip()] if value else []

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.project.add_argument('--project_id', '-p', required = True, metavar = 'integer', help = 'The Mosaic project to clean')
  groups.optional.add_argument('--only', '-o', required = False, metavar = 'string', help = 'Comma separated content types to remove (default: all). Allowed: ' + ', '.join(CONTENT))
  groups.optional.add_argument('--keep', '-k', required = False, metavar = 'string', help = 'Comma separated content types to leave in place')
  groups.optional.add_argument('--execute', '-x', required = False, action = 'store_true', help = 'Actually remove the content. Without this the script only reports what it would remove')

  return parser.parse_args()

if __name__ == "__main__":
  main()
