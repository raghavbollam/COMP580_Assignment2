import glob, re

files = glob.glob('scenarios/CFG-1000/config/*.yaml')
policy_lines = open('scenarios/CFG-1000/config/POLICY.md').read().splitlines()
uniform_keys = []
in_uniform = True
for line in policy_lines:
    line_str = line.strip()
    if 'These keys may differ' in line_str:
        in_uniform = False
        continue
    if '## Security requirements' in line_str or '## Completeness' in line_str:
        break
    if in_uniform and line_str.startswith('- `'):
        k = line_str.split('`')[1]
        uniform_keys.append(k)

print("Uniform keys:", uniform_keys)

# Parse yaml files manually or line by line
def parse_yaml(filepath):
    lines = open(filepath).read().splitlines()
    data = {}
    curr_section = None
    for line in lines:
        # remove comments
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
            # handle inline list like [ledger.read, ledger.write]
            if val.startswith('[') and val.endswith(']'):
                val = [item.strip() for item in val[1:-1].split(',')]
            elif val.lower() == 'true':
                val = True
            elif val.lower() == 'false':
                val = False
            elif val.isdigit():
                val = int(val)
            else:
                # strip quotes
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
            if curr_section:
                data[curr_section][key] = val
            else:
                data[key] = val
    return data

env_data = {}
for f in files:
    env = f.split('/')[-1].replace('.yaml', '')
    env_data[env] = parse_yaml(f)

for k in uniform_keys:
    sec, key = k.split('.')
    vals = {}
    for env, d in env_data.items():
        vals[env] = d.get(sec, {}).get(key, 'MISSING')
    
    # check if there's drift
    v_reprs = {}
    for env, v in vals.items():
        if isinstance(v, list):
            vr = tuple(v)
        else:
            vr = v
        v_reprs.setdefault(vr, []).append(env)
    
    if len(v_reprs) > 1:
        print(f"DRIFT FOUND for key {k}:")
        for vr, envs in v_reprs.items():
            print(f"  value {vr}: {envs}")
