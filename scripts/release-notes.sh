#!/usr/bin/env bash
# Compose release notes for a tag: every change in it, in full, followed by the
# history of what came before.
#
# The commit messages say why each change was made, which is the part worth
# keeping. An auto-generated list of subject lines throws that away.
#
#   scripts/release-notes.sh v0.6.0
set -euo pipefail

tag="${1:?usage: release-notes.sh <tag>}"
previous="$(git describe --tags --abbrev=0 "${tag}^" 2>/dev/null || true)"

if [ -n "$previous" ]; then
    range="${previous}..${tag}"
else
    range="$tag"
fi

# The changes in this release, newest first, with the reasoning intact.
#
# A squashed pull request brings its own headings down into the commit body.
# Left alone they sit at the same level as the subjects around them, so the
# sections of one change read as a list of separate ones. Each body is pushed
# two levels down to sit under the change it belongs to. Only `##` and deeper
# are moved: a lone `#` at the start of a line is far more likely to be a
# comment in an example than a heading.
for sha in $(git log --no-merges --pretty=format:'%H' "$range"); do
    git log -1 --pretty=format:'## %s%n' "$sha"
    echo
    git log -1 --pretty=format:'%b' "$sha" | sed -E 's/^(#{2,4}) /##\1 /'
    echo
done

echo

if [ -n "$previous" ]; then
    echo "**Full diff**: https://github.com/gheydon/ha-yvw/compare/${previous}...${tag}"
    echo
    echo "<details><summary>Everything before this</summary>"
    echo
    # Subject lines only: enough to see the shape of the project's history
    # without burying the release it belongs to.
    git log --no-merges --pretty=format:'- `%h` %s' "$previous" | sed 's/$//'
    echo
    echo
    echo "</details>"
fi
