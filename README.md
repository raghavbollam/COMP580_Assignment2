# COMP 580 Assignment 2: MinHash Agent Reuse

This project adds two MinHash-based optimizations to the provided Spartacus agent:

- **Task-level reuse:** safely reuse a previously verified answer and skip agent execution.
- **Content-level reuse:** replace repeated tool output with an identity marker or exact unified diff.

The implementation uses three-word shingles, 128 MinHash functions, 32 LSH bands, and fixed seed `580`. Experiments use `gemini-3.5-flash-lite` on eight datasets: `tickets`, `bugs`, `docs`, `citations`, `hosts`, `configs`, `threads`, and `logs`.

## Project layout

```text
.
├── minhash.py
├── policy.py
├── content.py
├── report.pdf
├── Assignment2_COMP_580-main/
├── Spartacus-main/
└── COMP580_Assignment2_report.pdf
```

The assignment datasets and Spartacus harness must remain at the paths shown above because `run_experiment.py` resolves them relative to the project root.

## Requirements

- Python 3.9 or newer
- A Gemini API key with access to `gemini-3.5-flash-lite`
- The provided assignment datasets and Spartacus v0.5.0 harness

The MinHash implementation, experiment runner, and report generator use only the Python standard library. The runner imports Spartacus directly from `Spartacus-main`, so installing it as a package is not required.

## Configure Gemini credentials

Store the key outside the repository:

```bash
mkdir -p ~/.config/spartacus
cat > ~/.config/spartacus/env <<'EOF'
GEMINI_API_KEY=replace-with-your-key
EOF
chmod 600 ~/.config/spartacus/env
```

Alternatively, export it for the current shell:

```bash
export GEMINI_API_KEY="replace-with-your-key"
```

Do not commit API keys.

## Run a smoke test

From the project root:

```bash
python3 run_experiment.py \
  --dataset tickets \
  --configuration baseline \
  --limit 3
```

Available configurations are:

- `baseline`
- `task`
- `content`
- `combined`

## Run the full evaluation

```bash
for configuration in baseline task content combined; do
  for dataset in tickets bugs docs citations hosts configs threads logs; do
    python3 run_experiment.py \
      --dataset "$dataset" \
      --configuration "$configuration"
  done
done
```

Each dataset/configuration invocation replaces its existing `metrics.jsonl`. Do not run a single task or smoke test into the main `results/` directory after a full run. Use a separate directory when experimenting:

```bash
python3 run_experiment.py \
  --dataset tickets \
  --configuration task \
  --task-id T-17ccf4 \
  --results-dir results-scratch
```

## Experiment options

The defaults used in the report are:

```text
model                 gemini-3.5-flash-lite
maximum turns         40
task threshold        0.85
content threshold     0.75
MinHash functions     128
shingle size          3 words
LSH bands             32
random seed           580
```

Override runner settings when needed:

```bash
python3 run_experiment.py \
  --dataset configs \
  --configuration combined \
  --task-thresh 0.85 \
  --content-thresh 0.75 \
  --max-turns 40
```

## Outputs

Results are written to:

```text
results/<configuration>/<dataset>/metrics.jsonl
results/<configuration>/<dataset>/<task-id>/answer.json
results/<configuration>/<dataset>/<task-id>/verifier.txt
results/<configuration>/<dataset>/<task-id>/content-audit.jsonl
```

`content-audit.jsonl` is created only when content reuse occurs. It records the reused source, MinHash similarity, character counts, savings, and exact replacement sent to the model.

