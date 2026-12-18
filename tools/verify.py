"""Check the explicit source package list, text files and local links offline."""
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

root = Path(__file__).resolve().parents[1]
package = (root / 'tools/package.ps1').read_text(encoding='utf-8')
entries = package.split("$files=@'\n", 1)[1].split("\n'@", 1)[0].splitlines()
if len(set(entries)) != len(entries) or 'LICENSE' not in entries:
    raise ValueError('Missing license or duplicate files')
if (root / '.git').exists():
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=root).decode().split('\0')[:-1]
    mismatch = set(entries) ^ set(tracked)
    if mismatch:
        raise ValueError('Source list differs from Git: ' + ', '.join(sorted(mismatch)))

sensitive = re.compile(
    r'(?i)(?:[a-z]:[\\/](?:users|documents and settings)[\\/]|/(?:home|Users)/[^/\s|]+/|'
    r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|'
    r'(?:gh[pousr]_|github_pat_|sk-|AIza)[\w-]{20,})')
links = 0
for name in entries:
    path = root / name
    if not path.is_file() or not path.resolve().is_relative_to(root) or path.is_symlink():
        raise ValueError(f'Invalid file: {name}')
    if path.suffix == '.png' and name in ('docs/brief.png', 'docs/full.png', 'docs/welcome.png'):
        continue
    data = path.read_text(encoding='utf-8')
    if '\x00' in data or data.startswith('\ufeff') or sensitive.search(data):
        raise ValueError(f'Check encoding, credentials or absolute paths: {name}')
    if path.suffix in ('.xaml', '.manifest', '.csproj', '.props'):
        ElementTree.fromstring(data)
    if path.suffix == '.json':
        json.loads(data)
    if path.suffix == '.md':
        for target in re.findall(r'\]\(([^)\s]+)\)',data):
            url = urlsplit(target)
            if url.scheme or not url.path:
                continue
            dest = (path.parent / unquote(url.path)).resolve()
            if dest.relative_to(root).as_posix() not in entries:
                raise ValueError(f'Broken relative link: {name} -> {target}')
            links += 1
print(f'PASS {len(entries)} source files, {links} local links, license, UTF-8, JSON, XML and sensitive patterns')
