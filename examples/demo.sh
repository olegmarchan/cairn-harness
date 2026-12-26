#!/usr/bin/env bash
# Reproduces the demo from the README: three small tasks, two of them in parallel, one dependent, run by a
# real agent CLI in a throwaway repository.
#
#   examples/demo.sh                 # uses Claude Code
#   AGENT=copilot examples/demo.sh   # or: claude, copilot, codemie-claude
#   NO_RUN=1 examples/demo.sh        # only create the repository and the task graph
#
# Warning: the agent runs with full edit and shell permissions inside the temporary repository and uses
# your agent account's quota. The context window is set to a deliberately tiny 40000 tokens so that a handoff
# happens on tasks this small; real projects should use the model's real window.
set -euo pipefail

AGENT="${AGENT:-claude}"
DIR="${DEMO_DIR:-$(mktemp -d)/textkit}"

command -v orch >/dev/null || { echo "orch is not on PATH; see the README install section" >&2; exit 1; }

mkdir -p "$DIR" && cd "$DIR"
git init -q -b main
git config user.name "Demo"
git config user.email "demo@example.com"
printf '__pycache__/\n*.pyc\n' > .gitignore
printf '# textkit\n\nA tiny text utility library used to demonstrate cairn-harness.\n' > README.md
git add . && git commit -qm "Initial commit"

orch init --no-agent-guidance --ctx-window 40000 --ctx-threshold 45 --max-sessions 5

orch add "Implement slugify() with unicode folding and length limit" \
  --body "Create slugify.py with slugify(text, max_length=None). Lowercase, fold accents to ASCII with unicodedata, replace runs of non-alphanumerics with a single hyphen, strip leading/trailing hyphens, and when max_length is set cut at a hyphen boundary without exceeding it. Create test_slugify.py with unittest covering at least 8 cases including accents, punctuation, empty input and truncation." \
  --accept "All slugify tests pass" --files "slugify.py,test_slugify.py" \
  --verify "python3 -m unittest -q test_slugify"

orch add "Implement word_count() and top_words()" \
  --body "Create wordcount.py with word_count(text) returning a dict of lowercase word -> count (words are runs of letters/digits/apostrophes) and top_words(text, n) returning the n most common as (word, count) tuples, ties broken alphabetically. Create test_wordcount.py with unittest covering at least 6 cases." \
  --accept "All wordcount tests pass" --files "wordcount.py,test_wordcount.py" \
  --verify "python3 -m unittest -q test_wordcount"

orch add "Add a command-line interface for slugify and word counts" \
  --body "Create cli.py (argparse) with subcommands: 'slug TEXT [--max-length N]' printing the slug, and 'top TEXT [-n N]' printing 'word count' lines. Reuse slugify.py and wordcount.py (already merged). Create test_cli.py that calls main(argv) and checks stdout (use contextlib.redirect_stdout)." \
  --accept "CLI tests pass and the whole suite passes" --files "cli.py,test_cli.py" --deps T1,T2 \
  --verify "python3 -m unittest -q && python3 cli.py slug 'Héllo, Wörld!' | grep -qx 'hello-world'"

orch ls
echo "Demo repository: $DIR"

if [ -n "${NO_RUN:-}" ]; then
  echo "NO_RUN is set: run it yourself with: cd '$DIR' && orch run --agent $AGENT -j 2"
  exit 0
fi

orch run --agent "$AGENT" -j 2
orch ls
orch viz --open
