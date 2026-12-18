"""Offline component check. Never open a user's messages or run a platform CLI."""
import json
import sqlite3
import sys
import review
import live_codex
import live_agy
import perspective
import nesting
import pulse

def main():
    for file in ('review', 'perspective', 'compare', 'discussion', 'experiment'):
        assert (review.ROOT/(file+'.txt')).read_text(encoding='utf8').strip()
        json.loads((review.ROOT/(file+'.schema.json')).read_text(encoding='utf8'))
    json.loads((review.ROOT/'nesting.schema.json').read_text(encoding='utf8'))
    review.agy_policy()
    with sqlite3.connect(':memory:') as db:
        db.execute('select 1')
    try:
        review.codex_path()
        codex_cli=True
    except ValueError:
        codex_cli=False
    try:
        review.agy_path()
        agy_cli=True
    except ValueError:
        agy_cli=False
    print(json.dumps(dict(engine=True,codexCLI=codex_cli,agyCLI=agy_cli,python=sys.version.split()[0])))

if __name__=='__main__':
    main()
