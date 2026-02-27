#!/usr/bin/env python3

"""Extract SCOWL entries from GitHub issue comments.

Reads issues/*.json and issues/*-comments.json, finds the last comment by
kevina containing SCOWL code blocks, extracts ```text code blocks, and
outputs the SCOWL entries to stdout. Diagnostics go to stderr.
"""

import argparse
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
import os
import contextlib
from collections import defaultdict

logger = logging.getLogger(__name__)

ISSUES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'issues')

SKIP_ISSUES = set()

# Rough pattern to check if a line looks like a SCOWL entry.
# e.g. "60: deplatform <v>: deplatformed, deplatforming, deplatforms"
SCOWL_LINE_RE = re.compile(r'\d\d.*:.*[A-Za-z].*<[a-z/]+>')

# Match fenced code blocks: ```text or plain ```
CODE_BLOCK_RE = re.compile(r'```(?:text)?\n(.*?)```', re.DOTALL)


def looks_like_scowl(text):
    """Return True if the text contains at least one SCOWL-looking line."""
    for line in text.splitlines():
        if SCOWL_LINE_RE.search(line):
            return True
    return False


def load_issue(number):
    path = os.path.join(ISSUES_DIR, f'{number}.json')
    with open(path) as f:
        return json.load(f)


def load_comments(number):
    path = os.path.join(ISSUES_DIR, f'{number}-comments.json')
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return json.load(f)


def get_issue_numbers():
    """Return sorted list of issue numbers from the issues directory."""
    numbers = set()
    for name in os.listdir(ISSUES_DIR):
        m = re.match(r'^(\d+)\.json$', name)
        if m:
            numbers.add(int(m.group(1)))
    return sorted(numbers)


def get_issue_labels(issue):
    return [l['name'] for l in issue.get('labels', [])]


def find_scowl_comment(comments):
    """Return the last comment by kevina containing a valid SCOWL code block, or None."""
    found = None
    for comment in comments:
        if comment['user']['login'] != 'kevina':
            continue
        body = comment.get('body', '')
        blocks = CODE_BLOCK_RE.findall(body)
        if any(looks_like_scowl(b) for b in blocks):
            found = comment
    return found


def extract_section_blocks(body, section_filter):
    """Extract ```text code blocks from the comment body, filtered by section.

    section_filter: 'extra', 'signature', 'other', or 'all'

    For 'extra' and 'signature', we look for section headings (### Extra,
    ## SCOWL entries – Extra, ### Signature, etc.) and return code blocks
    that appear under matching headings.

    For 'other', we return code blocks under headings that match neither
    extra nor signature.

    For 'all', we return all ```text code blocks.
    """

    # Split body into sections based on markdown headings (##, ###, etc.)
    # We want to associate each code block with its preceding heading.
    # Be careful not to treat # lines inside fenced code blocks as headings.
    lines = body.split('\n')
    sections = []  # list of (heading_text, content_lines)
    current_heading = ''
    current_lines = []
    in_code_block = False

    for line in lines:
        if line.startswith('```'):
            in_code_block = not in_code_block
            current_lines.append(line)
        elif not in_code_block and re.match(r'^#{1,6}\s+', line):
            if current_lines or current_heading:
                sections.append((current_heading, '\n'.join(current_lines)))
            current_heading = re.sub(r'^#{1,6}\s+', '', line).strip()
            current_lines = []
        else:
            current_lines.append(line)

    if current_lines or current_heading:
        sections.append((current_heading, '\n'.join(current_lines)))

    # Determine which headings match the filter
    results = []
    for heading, content in sections:
        heading_lower = heading.lower()
        is_extra = (('extra' in heading_lower or 'scowl' in heading_lower)
                    and 'signature' not in heading_lower)
        is_signature = 'signature' in heading_lower
        section = 'extra' if is_extra else 'signature' if is_signature else 'other'
        if section_filter == 'all':
            match = True
        else:
            match = section == section_filter
        if match:
            blocks = CODE_BLOCK_RE.findall(content)
            results.append((section, blocks))

    return results


def extract_issue(issue_number, section_filter='all', tally=None):
    """Extract SCOWL code blocks from a single GitHub issue.

    Parameters:
        issue_number (int): GitHub issue number to process
        section_filter (str): One of 'extra', 'signature', 'other', or 'all' (default: 'all')
        tally (dict, optional): Statistics dictionary. If None, creates a new one.

    Returns:
        list[tuple[str, str]]: List of (section, block_text) tuples (flattened format)
                               Returns empty list [] if issue cannot be processed
    """
    if tally is None:
        tally = {}
    tally.setdefault('processed', 0)
    tally.setdefault('no_comments', 0)
    tally.setdefault('no_scowl', 0)
    tally.setdefault('no_codeblock', 0)

    # Load issue - let exceptions propagate
    issue = load_issue(issue_number)

    # Load comments
    comments = load_comments(issue_number)
    if not comments:
        logger.debug(f"issue {issue_number}: no comments")
        tally['no_comments'] += 1
        return []

    # Find SCOWL comment
    scowl_comment = find_scowl_comment(comments)
    if scowl_comment is None:
        logger.debug(f"issue {issue_number}: no SCOWL comment by kevina")
        tally['no_scowl'] += 1
        return []

    # Extract blocks
    body = scowl_comment['body']
    section_blocks = extract_section_blocks(body, section_filter)
    if not section_blocks:
        logger.debug(f"issue {issue_number}: no {section_filter} code blocks found")
        tally['no_codeblock'] += 1
        return []

    # Flatten results: [(section, [blocks]), ...] -> [(section, block), ...]
    flattened = []
    for section, blocks in section_blocks:
        for block in blocks:
            flattened.append((section, block.strip()))

    tally['processed'] += 1
    return flattened


def parse_comma_separated(arg_list):
    """Parse a list of potentially comma-separated values into a flat list.

    Args:
        arg_list: List of strings, each potentially containing comma-separated values

    Returns:
        List of individual values (always returns a list, empty if no values)
    """
    result = []
    for val in arg_list:
        for part in val.split(','):
            part = part.strip()
            if part:
                result.append(part)
    return result


def find_issues(labels=[], exclude_labels=[], issues=[], skip_issues=[], author=None):
    """Return a list of issue numbers that match the filtering criteria.

    Parameters (all optional keyword arguments with empty list defaults):
        labels (list[str]): Only include issues with ALL of these labels (AND logic). Default: []
        exclude_labels (list[str]): Exclude issues with ANY of these labels (OR logic). Default: []
        issues (list[int]): Only include these specific issue numbers. Default: []
        skip_issues (list[int]): Exclude these specific issue numbers. Default: []
        author (str|None): Only include issues authored by this GitHub login. Default: None

    Returns:
        list[int]: Sorted list of issue numbers matching all criteria
    """
    # Get all issue numbers from directory
    all_numbers = get_issue_numbers()

    # Apply issue number filters
    if issues:
        # Filter to only requested issues
        numbers = [n for n in all_numbers if n in issues]
        # Log warning for requested issues not in directory
        missing = set(issues) - set(all_numbers)
        for num in sorted(missing):
            logger.warning(f"issue {num} not found in issues directory")
    else:
        numbers = all_numbers

    # Remove excluded issues
    numbers = [n for n in numbers if n not in skip_issues]

    # Apply label filters
    result = []
    for num in numbers:
        try:
            issue = load_issue(num)
        except FileNotFoundError:
            logger.warning(f"issue {num}: file not found")
            continue

        issue_labels = get_issue_labels(issue)
        issue_author = (issue.get('user') or {}).get('login')

        # Check author filter
        if author and issue_author != author:
            continue

        # Check label filters
        if labels:
            # Must have ALL labels (AND logic)
            if not all(l in issue_labels for l in labels):
                continue

        # Skip if has ANY excluded label (OR logic)
        if any(l in issue_labels for l in exclude_labels):
            continue

        result.append(num)

    return sorted(result)


def dump_issue(issue_number, extraction_results, stream=None):
    """Format and write extraction results to a stream.

    Parameters:
        issue_number (int): GitHub issue number
        extraction_results (list[tuple[str, str]]): Results from extract_issue()
        stream (file-like, optional): Output stream. Defaults to sys.stdout if None.

    Returns:
        None
    """
    if stream is None:
        stream = sys.stdout

    # Write header
    stream.write("#:\n")
    stream.write(f"#: https://github.com/en-wl/wordlist/issues/{issue_number}\n")
    stream.write("#:\n")

    # Write each section and block
    for section, block in extraction_results:
        stream.write("\n\n")
        stream.write(f"#: {section}\n\n")
        stream.write(block + "\n\n")

    # Write final blank line
    stream.write("\n")

def main_init():
    # Configure logging
    logging.basicConfig(
        level=logging.INFO,
        format='%(message)s',
        stream=sys.stderr
    )

    parser = argparse.ArgumentParser(
        description='Extract SCOWL entries from GitHub issue comments.')
    subparsers = parser.add_subparsers(dest='command', help='Available commands')

    # Common arguments for all subcommands
    def add_common_args(subparser):
        subparser.add_argument('--section', default='all',
                               choices=['extra', 'signature', 'other', 'all'],
                               help='Which code-block sections to include (default: all)')
        subparser.add_argument('--author', default=None,
                               help='Only include issues authored by this GitHub login')
        subparser.add_argument('--label', '--labels', dest='labels', action='append', default=[],
                               help='Only include issues with this label (repeatable, comma-separated)')
        subparser.add_argument('--exclude-labels', action='append', default=[],
                               help='Exclude issues with this label (repeatable, comma-separated)')
        subparser.add_argument('--issue', '--issues', dest='issues', action='append', default=[],
                               help='Limit to specific issue numbers (comma-separated, repeatable)')
        subparser.add_argument('--skip-issues', dest='skip_issues', action='append', default=[],
                               help='Exclude specific issue numbers (comma-separated, repeatable)')
        subparser.add_argument('--verbose', '-v', action='store_true',
                               help='Enable verbose logging')
        subparser.add_argument('pos_issues', metavar='ISSUE', nargs='*',
                               help='Limit to specific issue numbers')

    # dump subcommand
    dump_parser = subparsers.add_parser('dump', help='Extract and output SCOWL entries (default)')
    add_common_args(dump_parser)

    # prep subcommand
    prep_parser = subparsers.add_parser('prep', help='Prepare entries for merging into SCOWL.')
    add_common_args(prep_parser)
    prep_parser.add_argument('--adj-pos', action='store_true', default=False)

    # import subcommand
    import_parser = subparsers.add_parser('import', help='Import entries into database')
    add_common_args(import_parser)
    import_parser.add_argument('--db', default='llm.db',
                               help='Path to SQLite database file (default: llm.db)')
    import_parser.add_argument('--use-tags', action='store_true', default=False,
                               help='Tag each merge with issue number and section')

    args = parser.parse_args()
    if args.pos_issues:
        args.issues.extend(args.pos_issues)

    # Require a command
    if not args.command:
        parser.error('Please specify a command: dump, prep, import')

    if args.command == 'prep':
        has_filter = args.issues or args.labels or args.exclude_labels or args.author
        if not has_filter:
            parser.error('prep requires at least one issue filter (--issue, --label, --exclude-labels, or --author)')

    # Handle verbose flag
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # Parse all arguments with comma-separation support
    label_filter = parse_comma_separated(args.labels)
    exclude_label_filter = parse_comma_separated(args.exclude_labels)
    issue_filter = parse_comma_separated(args.issues)
    skip_issue_filter = parse_comma_separated(args.skip_issues)
    author_filter = args.author.strip() if args.author else None

    # Convert issue numbers to integers
    issue_filter = [int(x) for x in issue_filter]
    skip_issue_filter = [int(x) for x in skip_issue_filter]

    # Merge SKIP_ISSUES into skip_issues
    skip_issue_filter.extend(SKIP_ISSUES)

    # Find matching issues (handles missing files internally with logging)
    numbers = find_issues(
        labels=label_filter,
        exclude_labels=exclude_label_filter,
        issues=issue_filter,
        skip_issues=skip_issue_filter,
        author=author_filter
    )

    output_blocks = {}
    tally = {}

    # Extract issues
    for num in numbers:
        results = extract_issue(num, args.section, tally)
        if results:
            output_blocks[num] = results

    # Summary
    logger.debug("\n--- summary ---")
    logger.debug(f"extracted: {tally.get('processed', 0)}")
    if tally.get('no_comments', 0):
        logger.debug(f"skipped (no comments): {tally['no_comments']}")
    if tally.get('no_scowl', 0):
        logger.debug(f"skipped (no SCOWL comment): {tally['no_scowl']}")
    if tally.get('no_codeblock', 0):
        logger.debug(f"skipped (no code blocks): {tally['no_codeblock']}")

    return args.command, args, output_blocks

if __name__ == '__main__':
    cmd, args, output_blocks = main_init()

    if cmd == 'dump':

        for num in sorted(output_blocks.keys()):
            dump_issue(num, output_blocks[num])
        exit(0)

    elif cmd == 'prep':

        groups = defaultdict(list)

        nums = set()
        for num, extraction_results in output_blocks.items():
            nums.add(num)
            for section, block in extraction_results:
                for group in re.split(r'\n\s*\n', block):
                    final_section = 'signature' if section == 'signature' else 'extra'
                    groups[final_section].append((num, group))
        nums = sorted(nums)

        preview_outputs = {}
        for section in ('signature', 'extra'):
            fn = f"scowl/data/{section}.new"
            with contextlib.suppress(FileNotFoundError):
                os.remove(fn)
            if section not in groups:
                continue
            tag = '[s]' if section == 'signature' else '[e]'
            print(f"\n*** {section} ***\n")
            with open(fn, 'w') as f:
                f.write(f"#:: merge {tag} :adjust-pos\n\n")
                for num, group in groups[section]:
                    f.write(f"# Issue #{num}\n")
                    f.write(group)
                    f.write("\n\n")
            scowl_cmd = ('scowl/scowl', '--db', 'scowl/scowl.db', 'merge')
            if args.adj_pos:
                with open(fn, 'rb') as f:
                    ret = subprocess.run((*scowl_cmd, '--adj-pos=only'), stdin=f)
                if ret.returncode != 0:
                    continue
            with open(fn, 'rb') as f:
                result = subprocess.run((*scowl_cmd, '--adj-pos=skip', '--preview'),
                                        stdin=f, capture_output=True, text=True)
            preview_outputs[section] = result.stdout
            print(result.stdout, end='')

        # --- SCOWL-status report ---
        os.makedirs('tmp', exist_ok=True)
        empty_db = os.path.join('tmp', 'empty.db')
        if not os.path.exists(empty_db):
            subprocess.run(('scowl/scowl', '--db', empty_db, 'init-db'), check=True)
        tmp_db = os.path.join('tmp', 'preview.db')
        shutil.copy2(empty_db, tmp_db)

        for section, output in preview_outputs.items():
            if output.strip():
                subprocess.run(('scowl/scowl', '--db', tmp_db, 'merge', '--no-post'),
                               input=f"#:: merge\n\n{output}", text=True, check=True)

        conn = sqlite3.connect(tmp_db)

        new_group_ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT group_id FROM scowl_data WHERE tag IN ('[e]', '[s]')"
        ).fetchall()]

        # size_groups[new_size][category] = [gi, ...]
        # categories: 'all_core', 'all_prev', 'all_other', 'some', 'prev_considered'
        size_groups = defaultdict(lambda: defaultdict(list))

        for gid in new_group_ids:
            base_pos = conn.execute(
                "SELECT base_pos FROM groups WHERE group_id = ?", (gid,)
            ).fetchone()[0]

            lemma = conn.execute(
                "SELECT word FROM words WHERE group_id = ? AND word_id = lemma_id "
                "ORDER BY word_id LIMIT 1", (gid,)
            ).fetchone()[0]

            word_rows = conn.execute(
                "SELECT word, pos FROM words WHERE group_id = ? ORDER BY word_id",
                (gid,)
            ).fetchall()
            seen = set()
            all_words = []
            word_poses = {}
            for word, pos in word_rows:
                if word not in seen:
                    seen.add(word)
                    all_words.append(word)
                    word_poses[word] = set()
                word_poses[word].add(pos)

            word_in_scowl = {}
            word_prev = {}
            word_is_poss = {}
            word_new_size = {}

            for word in all_words:
                poses = word_poses[word]
                word_is_poss[word] = all(p.endswith('p') for p in poses)

                new_size_row = conn.execute(
                    "SELECT MIN(size) FROM scowl_ "
                    "WHERE word = ? AND tag IN ('[e]', '[s]')", (word,)
                ).fetchone()
                new_size = new_size_row[0] if new_size_row and new_size_row[0] is not None else None
                word_new_size[word] = new_size

                word_in_scowl[word] = conn.execute(
                    "SELECT DISTINCT size, tag FROM scowl_ "
                    "WHERE word = ? AND tag NOT IN ('[e]', '[s]') AND size <= ? "
                    "ORDER BY size, tag", (word, new_size)
                ).fetchall() if new_size else []

                word_prev[word] = conn.execute(
                    "SELECT DISTINCT size, tag FROM scowl_ "
                    "WHERE word = ? AND tag IN ('[e0]', '[s0]') AND size > ? "
                    "ORDER BY size, tag", (word, new_size)
                ).fetchall() if new_size else []

            non_poss = [w for w in all_words if not word_is_poss[w]]
            np_with_size = [w for w in non_poss if word_new_size[w] is not None]
            if not np_with_size:
                continue
            group_new_size = min(word_new_size[w] for w in np_with_size)

            np_in_scowl = [w for w in non_poss if word_in_scowl[w]]
            np_prev = [w for w in non_poss if not word_in_scowl[w] and word_prev[w]]
            np_new = [w for w in non_poss if not word_in_scowl[w] and not word_prev[w]]

            gi = {
                'base_pos': base_pos, 'lemma': lemma, 'words': all_words,
                'word_in_scowl': word_in_scowl, 'word_prev': word_prev,
                'word_is_poss': word_is_poss,
            }

            if np_new:
                if np_in_scowl or np_prev:
                    size_groups[group_new_size]['some'].append(gi)
            elif np_in_scowl:
                all_entries = set()
                for w in non_poss:
                    all_entries.update(word_in_scowl[w])
                tags = {t for _, t in all_entries}
                has_core = '' in tags
                has_prev = tags & {'[e0]', '[s0]'}
                if has_core:
                    size_groups[group_new_size]['all_core'].append(gi)
                elif has_prev:
                    size_groups[group_new_size]['all_prev'].append(gi)
                else:
                    size_groups[group_new_size]['all_other'].append(gi)
            elif np_prev:
                size_groups[group_new_size]['prev_considered'].append(gi)

        conn.close()

        def _fmt_entries(entries):
            parts = []
            for size, tag in entries:
                if tag == '':
                    parts.append(f"{size} (core)")
                elif tag in ('[e0]', '[s0]'):
                    parts.append(f"{size} (prev issue)")
                else:
                    parts.append(f"{size} {tag}")
            return ', '.join(parts)

        if size_groups:
            print("\n*** SCOWL status report ***")

            cat_headers = [
                ('all_core',  'All words already in SCOWL: core (skip)'),
                ('all_prev',  'All words already in SCOWL: prev issue (skip)'),
                ('all_other', 'All words already in SCOWL: other sources (keep)'),
                ('some',      'Some words already in SCOWL (needs review)'),
                ('prev_considered', 'Previously considered'),
            ]

            for new_size in sorted(size_groups):
                cats = size_groups[new_size]
                for cat_key, cat_label in cat_headers:
                    groups = cats.get(cat_key)
                    if not groups:
                        continue
                    print(f"\n--- New size {new_size}: {cat_label} ---\n")
                    for gi in sorted(groups, key=lambda g: g['lemma'].lower()):
                        words_str = ', '.join(gi['words'])
                        print(f"  {gi['lemma']} <{gi['base_pos']}>: {words_str}")
                        if cat_key.startswith('all_') or cat_key == 'prev_considered':
                            entries = set()
                            src = 'word_in_scowl' if cat_key.startswith('all_') else 'word_prev'
                            for w in gi['words']:
                                if not gi['word_is_poss'][w]:
                                    entries.update(gi[src][w])
                            label = 'in SCOWL at' if cat_key.startswith('all_') else 'at'
                            print(f"    {label} {_fmt_entries(sorted(entries))}")
                        else:
                            for w in gi['words']:
                                if gi['word_in_scowl'][w]:
                                    print(f"    {w}: in SCOWL at {_fmt_entries(gi['word_in_scowl'][w])}")
                                elif gi['word_prev'][w]:
                                    print(f"    {w}: previously considered at {_fmt_entries(gi['word_prev'][w])}")
                                else:
                                    print(f"    {w}: NEW")
                        print()

        print("\n***")
        if len(nums) == 1:
            closes_str = f"Closes #{nums[0]}."
        else:
            closes_str = (f"Closes #{nums[0]}; "
                          + '; '.join(f"closes #{num}" for num in nums[1:])
                          + '.')
        print(closes_str)

    elif cmd == 'import':

        had_errors = False

        for num, extraction_results in output_blocks.items():
            for section, block in extraction_results:
                if section == 'signature':
                    section = 'sig'

                scowl_cmd = ['scowl/scowl', '--db', args.db, 'merge', '--no-post']
                proc = subprocess.Popen(scowl_cmd, stdin=subprocess.PIPE, text=True)
                pipe = proc.stdin

                if args.use_tags:
                    pipe.write(f"#:: merge [{num}-{section}]\n\n")
                else:
                    pipe.write("#:: merge\n\n")

                pipe.write(block)
                pipe.write("\n")

                pipe.close()

                ret = proc.wait()
                if ret != 0:
                    logger.error(f"scowl merge failed for issue {num} section {section} (exit code {ret})")
                    had_errors = True

        if had_errors:
            logger.error("Import completed with errors")
            exit(1)

    exit(0)
