#!/bin/bash
#
# Copyright (C) 2026 GNS3 Technologies Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

#
# Sync appliances and symbols from the registry and create a pull request.
# Run from a clean base branch with Python 3, push access to origin, and gh authenticated.
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

BASE_BRANCH=$(git branch --show-current)
if [[ -z "$BASE_BRANCH" ]]; then
    echo "Error: Cannot create a pull request from a detached HEAD." >&2
    exit 1
fi

LOCAL_CHANGES=$(git status --porcelain --ignored --untracked-files=all -- gns3server/appliances gns3server/custom_symbols)
if [[ -n "$LOCAL_CHANGES" ]]; then
    echo "Error: Appliance and symbol directories must not contain local changes or untracked files." >&2
    exit 1
fi

TEMP_DIR=$(mktemp -d)
trap 'rm -rf -- "$TEMP_DIR"' EXIT
git clone https://github.com/GNS3/gns3-registry.git "$TEMP_DIR/registry"

if [[ ! -d "$TEMP_DIR/registry/appliances" || ! -d "$TEMP_DIR/registry/symbols" ]] ||
   ! find "$TEMP_DIR/registry/appliances" -maxdepth 1 -type f -name '*.gns3a' -print -quit | grep -q .; then
    echo "Error: Registry clone does not contain appliances and symbols." >&2
    exit 1
fi

find gns3server/appliances gns3server/custom_symbols -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$TEMP_DIR/registry/appliances/." gns3server/appliances/
cp -a "$TEMP_DIR/registry/symbols/." gns3server/custom_symbols/
find gns3server/custom_symbols -maxdepth 1 -type f \( -name '*.txt' -o -name '*.rst' -o -name '*.md' \) -delete

git add -A -- gns3server/appliances gns3server/custom_symbols
if git diff --cached --quiet -- gns3server/appliances gns3server/custom_symbols; then
    echo "No appliance or symbol changes to submit."
    exit 0
fi

if ! command -v gh >/dev/null 2>&1; then
    echo "Error: GitHub CLI (gh) is required to create a pull request." >&2
    exit 1
fi

PR_BODY="$TEMP_DIR/pr-body.md"
{
    echo "Syncs appliances and symbols from https://github.com/GNS3/gns3-registry."
    for directory in appliances custom_symbols; do
        if [[ "$directory" == appliances ]]; then
            printf '\n## Appliance changes\n\n'
        else
            printf '\n## Symbol changes\n\n'
        fi
        found=false
        git diff --cached --no-renames --name-status -z -- "gns3server/$directory" > "$TEMP_DIR/changes"
        while IFS= read -r -d '' status && IFS= read -r -d '' path; do
            case "$status" in
                A) change="Added" ;;
                D) change="Removed" ;;
                *) change="Updated" ;;
            esac
            if [[ "$directory" == appliances && "$path" == *.gns3a ]]; then
                if [[ "$status" == D ]]; then
                    object="HEAD:$path"
                else
                    object=":$path"
                fi
                name=$(git show "$object" | python3 -c '
import json
import sys

try:
    name = json.load(sys.stdin)["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
    sys.exit(f"Error reading appliance name from {sys.argv[1]}: {error}")
print(name.strip())
' "$path")
                printf -- '- %s: %s (`%s`)\n' "$change" "$name" "${path#gns3server/$directory/}"
            else
                printf -- '- %s: `%s`\n' "$change" "${path#gns3server/$directory/}"
            fi
            found=true
        done < "$TEMP_DIR/changes"
        if [[ "$found" == false ]]; then
            echo "None."
        fi
    done
} > "$PR_BODY"

PR_BRANCH="feat/update-appliances-$(date -u +%Y%m%d)-$$"
PR_TITLE="feat: update appliances"
git switch -c "$PR_BRANCH"
git commit --only -m "$PR_TITLE" -- gns3server/appliances gns3server/custom_symbols
git push --set-upstream origin "$PR_BRANCH"
gh pr create \
    --repo GNS3/gns3-server \
    --base "$BASE_BRANCH" \
    --head "$PR_BRANCH" \
    --title "$PR_TITLE" \
    --label "appliance-bundle" \
    --body-file "$PR_BODY"
git switch "$BASE_BRANCH"
