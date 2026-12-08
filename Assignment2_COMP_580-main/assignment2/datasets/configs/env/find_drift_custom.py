import glob, json

scenario_dir = 'scenarios/CFG-1646/config'
files = glob.glob(f'{scenario_dir}/*.yaml')
policy_lines = open(f'{scenario_dir}/POLICY.md').read().splitlines()
uniform_keys = []
in_uniform = True
for line in policy_lines:
    line_str = line.strip()
    if 'These keys may differ' in line_str or '## Keys that may differ' in line_str or 'may differ' in line_str.lower():
        in_uniform = False
        continue
    if '## Security requirements' in line_str or '## Completeness' in line_str or 'Security' in line_str:
        break
    if in_uniform and line_str.startswith('- `'):
        k = line_str.split('`')[1]
        uniform_keys.append(k)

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
            else:
                try:
                    if '.' in val:
                        val = float(val)
                    else:
                        val = int(val)
                except ValueError:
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
    if '.' not in k:
        continue
    sec, key = k.split('.', 1)
    vals = {}
    for env, d in env_data.items():
        vals[env] = d.get(sec, {}).get(key, '__MISSING__')
    
    counts = {}
    for env, v in vals.items():
        v_repr = tuple(v) if isinstance(v, list) else v
        counts.setdefault(v_repr, []).append(env)
    
    if len(counts) > 1:
        for v_repr, envs in counts.items():
            if len(envs) == 1:
                print(f"Key: {k}, Env: {envs[0]}, Val: {v_repr}")
