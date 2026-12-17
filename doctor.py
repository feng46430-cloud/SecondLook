"""Offline component check. Never open a user's messages or run a platform CLI."""
import json
import sqlite3
import sys
import review
import live_codex
import perspective

def main():
    for file in ('review', 'perspective', 'compare', 'discussion', 'experiment'):
        assert (review.ROOT/(file+'.txt')).read_text(encoding='utf8').strip()
        json.loads((review.ROOT/(file+'.schema.json')).read_text(encoding='utf8'))
    with sqlite3.connect(':memory:') as db:
        db.execute('select 1')
    try:
        review.codex_path()
        cli=True
    except ValueError:
        cli=False
    print(json.dumps(dict(engine=True,codexCLI=cli,python=sys.version.split()[0])))

if __name__=='__main__':
    main()
