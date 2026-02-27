#!/bin/bash
set -e

# Install smudge/clean filter for scowl submodule.
# Run once after cloning (and after `git submodule update --init`).

SCOWL_GIT_DIR=".git/modules/scowl"

# Define the filter in the submodule's local git config
git -C scowl config filter.local-tag-rename.smudge \
    "sed -e '1s/\\[extra\\]/[e0]/' -e '1s/\\[+\\]/[s0]/'"
git -C scowl config filter.local-tag-rename.clean \
    "sed -e '1s/\\[e0\\]/[extra]/' -e '1s/\\[s0\\]/[+]/'"
git -C scowl config filter.local-tag-rename.required true

# Assign the filter to the two data files (local attributes, not committed in scowl)
cat > "$SCOWL_GIT_DIR/info/attributes" <<'EOF'
data/extra     filter=local-tag-rename
data/signature filter=local-tag-rename
EOF

# Re-checkout to refresh working tree with smudge applied
git -C scowl checkout -- data/extra data/signature

echo "scowl filter installed."
