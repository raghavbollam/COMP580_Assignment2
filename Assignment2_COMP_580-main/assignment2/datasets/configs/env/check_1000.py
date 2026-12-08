import glob, json, os

def parse_yaml(filepath):
    lines = open(filepath).read().splitlines()
    data = {}
    curr_section = None
    for line in lines:
        line = line.split('#')[0].strip()
        if not line:
            continue
        if line.endswith(':'):
            curr_section = line[:-1].strip()
            data[curr_section] = {}
        elif ':' in line:
            parts = line.split(':', 1)
            key = parts[0].strip()
            val = parts[1].strip()
            if val.startswith('[') and val.endswith(']'):
                val = [item.strip() for item in val[1:-1].split(',')]
            elif val.lower() == 'true':
                val = True
            elif val.lower() == 'false':
                val = False
            elif val.isdigit():
                val = int(val)
            else:
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
            if curr_section:
                data[curr_section][key] = val
            else:
                data[key] = val
    return data

scenario = "CFG-1000"
scenario_dir = f"scenarios/{scenario}/config"
files = glob.glob(os.path.join(scenario_dir, "*.yaml"))

env_data = {}
for f in files:
    env = os.path.basename(f).replace('.yaml', '')
    env_data[env] = parse_yaml(f)

print("Checking security requirements for", scenario)
for env, d in env_data.items():
    tls_verify = d.get('tls', {}).get('verify')
    auth_allow_anonymous = d.get('auth', {}).get('allow_anonymous')
    print(env, "tls.verify:", tls_verify, "auth.allow_anonymous:", auth_allow_anonymous)
    if tls_verify is not True:
        print(f"-> Insecure env: {env}, key: tls.verify")
    if auth_allow_anonymous is not False:
        print(f"-> Insecure env: {env}, key: auth.allow_anonymous")
