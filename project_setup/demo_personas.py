import configparser
import json
import os
import secrets
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from _bootstrap import base_parser, init, fail, warning

"""
Create the FICTIONAL demo-persona accounts used by the Mosaic demo cases, entirely through the API.

The personas (personas.json, written by demo_cases/build_demo_cases.py) are invented clinical team
members; every surname carries "(Demo Persona)". Each needs a real mailbox, because Mosaic emails a
confirmation link before an account can be used, so use addresses you receive, e.g. plus addresses:
--email_template 'award+demo-{key}@frameshift.io'.

Actions, run in this order:
  create   sign up any persona without an account. A strong password is generated for each and
           written to the secrets file before the sign-up request is sent. If the instance has a
           sign-up whitelist, the address is whitelisted first (needs a super admin token).
           Then follow the confirmation link in each email.
  tokens   create an API token for every confirmed persona and store it in the secrets file.
  status   show which personas have accounts, confirmed emails and tokens.

The secrets file holds passwords and tokens: it is created readable only by you. Keep it out of
version control. The demo loader reads it (load_demo_case.py --personas_file).
"""

# Mosaic allows 5 sign-up / token requests per 10 seconds from one address in production
SECURITY_PAUSE = 2.5

def main():
  args = parse_command_line()
  api_mosaic = init(args)

  with open(args.personas) as handle:
    personas = json.load(handle)
  store = read_secrets(args.secrets)

  for key, persona in personas.items():
    if not store.has_section(key):
      store.add_section(key)
    if args.email_template:
      email = args.email_template.format(key = key)
      if store.get(key, 'email', fallback = email) != email:
        fail(f'{key} already has email {store.get(key, "email")} in {args.secrets}; it does not match --email_template')
      store.set(key, 'email', email)
    elif not store.get(key, 'email', fallback = None):
      fail('--email_template is required until every persona has an email in the secrets file')
  write_secrets(store, args.secrets)

  if args.action == 'create':
    create(api_mosaic, personas, store, args)
  elif args.action == 'tokens':
    tokens(api_mosaic, personas, store, args)
  status(api_mosaic, personas, store)

# The user id for an email, or None. The route returns only {user_id}, and an error when not found
def find_user(api_mosaic, email):
  try:
    return api_mosaic.get_user_by_email(email).get('user_id')
  except Exception:
    return None

def create(api_mosaic, personas, store, args):
  print('Creating demo persona accounts')
  for key, persona in personas.items():
    email = store.get(key, 'email')
    if find_user(api_mosaic, email):
      print(f'  {key}: account exists ({email})')
      continue
    if not store.get(key, 'password', fallback = None):
      # Mosaic requires 12+ characters with upper and lower case letters and a number
      store.set(key, 'password', secrets.token_urlsafe(18) + 'Aa1')
      write_secrets(store, args.secrets)
    try:
      sign_up(api_mosaic, key, persona, store)
    except Exception as e:
      if 'already exists' in str(e).lower():
        print(f'  {key}: an account already exists for {email} or username {persona["username"]}; not created')
        continue
      if 'whitelist' in str(e).lower() or 'permission to create an account' in str(e).lower():
        print(f'  {key}: whitelisting {email}')
        try:
          api_mosaic.post_to_whitelist(email)
        except Exception as e2:
          fail(f'Sign-up needs {email} on the whitelist, and whitelisting failed (needs a super admin token): {e2}')
        sign_up(api_mosaic, key, persona, store)
      else:
        fail(f'Sign-up failed for {key} ({email}): {e}')
    print(f'  {key}: signed up {persona["first"]} {persona["last"]} <{email}>; follow the confirmation link in the email')

def sign_up(api_mosaic, key, persona, store):
  time.sleep(SECURITY_PAUSE)
  api_mosaic.post_signup(store.get(key, 'email'), persona['username'], persona['first'], persona['last'], store.get(key, 'password'))

def tokens(api_mosaic, personas, store, args):
  print('Creating API tokens')
  for key in personas:
    if store.get(key, 'token', fallback = None):
      print(f'  {key}: token exists')
      continue
    if not store.get(key, 'password', fallback = None):
      warning(f'{key}: no password in the secrets file (was the account created by this script?); skipped')
      continue
    time.sleep(SECURITY_PAUSE)
    try:
      token = api_mosaic.post_access_token(store.get(key, 'email'), store.get(key, 'password'), 'Mosaic demo persona (fabricated demo content)')
    except Exception as e:
      if 'confirm' in str(e).lower():
        warning(f'{key}: email not confirmed yet; follow the link sent to {store.get(key, "email")}, then rerun')
      else:
        warning(f'{key}: token request failed: {e}')
      continue
    store.set(key, 'token', token['token'])
    # Confirm the token works, and record the persona's user id from their own profile
    store.set(key, 'user_id', str(api_mosaic.with_token(token['token']).get_user()['id']))
    write_secrets(store, args.secrets)
    print(f'  {key}: token created (user id {store.get(key, "user_id")})')

def status(api_mosaic, personas, store):
  print('Demo personas')
  for key, persona in personas.items():
    email = store.get(key, 'email', fallback = '')
    has_token = bool(store.get(key, 'token', fallback = None))
    state = 'ready' if has_token else 'awaiting confirmation or token' if find_user(api_mosaic, email) else 'no account'
    print(f'  {key:11} {persona["first"] + " " + persona["last"]:36} {email:45} {state}')

def read_secrets(path):
  store = configparser.ConfigParser(interpolation = None)
  if os.path.exists(path):
    store.read(path)
  return store

def write_secrets(store, path):
  descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  with os.fdopen(descriptor, 'w') as handle:
    handle.write('# Mosaic demo personas (FICTIONAL). Passwords and API tokens: keep private, do not commit.\n')
    store.write(handle)
  os.chmod(path, 0o600)

# Input options
def parse_command_line():
  parser, groups = base_parser()

  groups.required.add_argument('--action', '-x', required = True, choices = ['create', 'tokens', 'status'], help = 'create, tokens or status')
  groups.required.add_argument('--personas', '-r', required = True, metavar = 'string', help = 'personas.json from the demo_cases directory')
  groups.required.add_argument('--secrets', '-s', required = True, metavar = 'string', help = 'The ini file holding persona emails, passwords and tokens (created if missing, mode 600)')
  groups.optional.add_argument('--email_template', '-e', required = False, metavar = 'string', help = 'Email address per persona, with {key} for the persona key, e.g. award+demo-{key}@frameshift.io')

  return parser.parse_args()

if __name__ == "__main__":
  main()
