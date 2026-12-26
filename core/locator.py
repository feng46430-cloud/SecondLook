"""Pure local session locator and platform CLI infrastructure for SecondLook v3."""
import base64
from contextlib import closing, contextmanager
import json
import ntpath
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from urllib.parse import unquote

HOME = Path.home()
ID_RE = re.compile(r'[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}')
PROVIDERS = {'Codex': '.codex', 'AGY': '.gemini/antigravity'}
NEW_CHAT = frozenset(('新聊天', '新对话', 'New chat', 'New thread'))
_AGY_TIERED = re.compile(r'^([a-z0-9-]+)-tiered-(low|medium|high|xhigh)$')
_AGY_TIER_SUFFIX = re.compile(r'^(.+)-(low|medium|high|xhigh)$')
VALID_EFFORTS = ('low', 'medium', 'high', 'xhigh')


def local_workspace(raw: str | None) -> bool:
    """Allow any existing local Windows drive path, keeping traversal checks only."""
    if not isinstance(raw, str) or not raw:
        return False
    if raw.startswith('file:///'):
        raw = unquote(raw[8:])
    raw = raw.removeprefix('\\\\?\\')
    norm = ntpath.normpath(raw)
    if not re.match(r'^[A-Za-z]:\\', norm):
        return False
    if os.name != 'nt':
        return True
    try:
        resolved = ntpath.normpath(str(Path(raw).resolve()))
        return bool(re.match(r'^[A-Za-z]:\\', resolved))
    except (OSError, RuntimeError, ValueError):
        return False


def _normalize_root(raw: str) -> str:
    clean = unquote(raw[8:]) if raw.startswith('file:///') else raw
    clean = clean.removeprefix('\\\\?\\')
    return str(Path(clean).resolve())


def codex_account(profile: str | None = None) -> str | None:
    name = profile or os.environ.get('SECONDLOOK_CODEX_PROFILE', '.codex')
    if not re.fullmatch(r'\.codex(?:-[A-Za-z0-9_-]+)?', name):
        return None
    try:
        base = HOME / name
        if not base.is_dir() or base.resolve() != HOME.resolve() / name:
            return None
        return name
    except (OSError, RuntimeError):
        return None


def codex_home(profile: str | None = None) -> Path:
    account = codex_account(profile)
    if not account:
        raise ValueError('无法确认当前窗口的 Codex 账号目录。')
    return HOME / account


def list_codex_accounts() -> list[str]:
    """Discover valid local ~/.codex* account directories deterministically."""
    found: list[str] = []
    try:
        entries = list(HOME.iterdir())
    except OSError:
        return found
    for p in entries:
        if not p.is_dir():
            continue
        name = p.name
        if not re.fullmatch(r'\.codex(?:-[A-Za-z0-9_-]+)?', name):
            continue
        if codex_account(name) == name:
            found.append(name)
    # Deterministic order: primary .codex first, then secondary profiles alphabetically.
    found.sort(key=lambda n: (0 if n == '.codex' else 1, n.lower()))
    return found


AGY_ACCOUNTS_DIR: Path | None = None
_AGY_PROFILE_RE = re.compile(r'^[A-Za-z0-9_-]{1,32}$')


def agy_accounts_root() -> Path:
    if AGY_ACCOUNTS_DIR is not None:
        return Path(AGY_ACCOUNTS_DIR)
    local_app = os.environ.get('LOCALAPPDATA') or str(HOME / 'AppData' / 'Local')
    return Path(local_app) / 'SecondLook' / 'accounts' / 'agy'


def agy_account(profile: str | None = None) -> str | None:
    name = str(profile or '').strip()
    if not name or name.lower() == 'default':
        return 'default'
    if not _AGY_PROFILE_RE.fullmatch(name):
        return None
    try:
        root = agy_accounts_root()
        base = root / name
        if not base.is_dir() or base.resolve() != root.resolve() / name:
            return None
        return name
    except (OSError, RuntimeError):
        return None


def agy_home(profile: str | None = None) -> Path | None:
    acc = agy_account(profile)
    if acc is None or acc == 'default':
        return None
    return agy_accounts_root() / acc


def list_agy_accounts() -> list[str]:
    """Return ['default', ...secondary isolated AGY account dirs] deterministically."""
    secondary: list[str] = []
    try:
        root = agy_accounts_root()
        if root.is_dir():
            for p in root.iterdir():
                if not p.is_dir():
                    continue
                name = p.name
                if name.lower() == 'default' or not _AGY_PROFILE_RE.fullmatch(name):
                    continue
                if agy_account(name) == name:
                    secondary.append(name)
    except OSError:
        pass
    secondary.sort(key=str.lower)
    return ['default'] + secondary


_CODEX_ACCOUNT_INFO_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}
_CODEX_PLAN_LABELS: dict[str, str] = {
    'prolite': 'Pro',
    'pro': 'Pro',
    'plus': 'Plus',
    'team': 'Team',
    'enterprise': 'Enterprise',
    'free': 'Free',
}


def _decode_jwt_payload(token: str | None) -> dict:
    if not isinstance(token, str):
        return {}
    parts = token.split('.')
    if len(parts) < 2 or not parts[1]:
        return {}
    try:
        seg = parts[1] + ('=' * (-len(parts[1]) % 4))
        raw = base64.urlsafe_b64decode(seg.encode('ascii'))
        data = json.loads(raw.decode('utf-8'))
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError, UnicodeError):
        return {}


def _format_codex_plan(plan: str) -> str:
    p = str(plan or '').strip().lower()
    if not p:
        return ''
    return _CODEX_PLAN_LABELS.get(p, p[:1].upper() + p[1:])


def _codex_account_fallback(acc: str) -> dict[str, str]:
    return {
        'profile': acc,
        'name': '',
        'plan': '',
        'plan_label': '',
        'label': acc,
        'short_label': acc,
    }


def codex_account_info(profile: str | None = None) -> dict[str, str]:
    """Read non-sensitive display info (name, plan) from local auth.json with mtime+size cache."""
    acc = codex_account(profile)
    if not acc:
        return _codex_account_fallback(str(profile or ''))
    cache_key = ''
    try:
        auth_path = HOME / acc / 'auth.json'
        cache_key = os.path.normcase(str(auth_path))
        if not auth_path.is_file():
            _CODEX_ACCOUNT_INFO_CACHE.pop(cache_key, None)
            return _codex_account_fallback(acc)
        st = auth_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        cached = _CODEX_ACCOUNT_INFO_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            return dict(cached[2])
        raw = json.loads(auth_path.read_text(encoding='utf-8'))
        toks = raw.get('tokens') if isinstance(raw, dict) and isinstance(raw.get('tokens'), dict) else {}
        id_payload = _decode_jwt_payload(toks.get('id_token'))
        ac_payload = _decode_jwt_payload(toks.get('access_token'))
        raw_name = id_payload.get('name')
        name = re.sub(r'[\x00-\x1f\x7f]+', ' ', raw_name).strip() if isinstance(raw_name, str) else ''
        id_auth = id_payload.get('https://api.openai.com/auth')
        ac_auth = ac_payload.get('https://api.openai.com/auth')
        raw_plan = id_auth.get('chatgpt_plan_type') if isinstance(id_auth, dict) else None
        if not isinstance(raw_plan, str) or not raw_plan.strip():
            raw_plan = ac_auth.get('chatgpt_plan_type') if isinstance(ac_auth, dict) else None
        plan = raw_plan.strip().lower() if isinstance(raw_plan, str) else ''
        plan_label = _format_codex_plan(plan)
        if name and plan_label:
            label = f'{name} · {plan_label} ({acc})'
            short_label = f'{name}·{plan_label}'
        elif name:
            label = f'{name} ({acc})'
            short_label = name
        elif plan_label:
            label = f'{plan_label} ({acc})'
            short_label = f'{plan_label} ({acc})'
        else:
            label = acc
            short_label = acc
        info = {
            'profile': acc,
            'name': name,
            'plan': plan,
            'plan_label': plan_label,
            'label': label,
            'short_label': short_label,
        }
        _CODEX_ACCOUNT_INFO_CACHE[cache_key] = (sig[0], sig[1], info)
        return dict(info)
    except (OSError, ValueError, TypeError, RuntimeError):
        if cache_key:
            _CODEX_ACCOUNT_INFO_CACHE.pop(cache_key, None)
        return _codex_account_fallback(acc)


def provider_home(provider: str, codex_profile: str | None = None) -> Path:
    if provider == 'Codex':
        return codex_home(codex_profile)
    return HOME / PROVIDERS[provider]


def canonical_model(provider: str, model: str | None) -> str | None:
    if not isinstance(model, str):
        return model
    if provider == 'AGY' and (m := _AGY_TIERED.fullmatch(model)):
        return f'{m.group(1)}-{m.group(2)}'
    return model


def split_agy_model(model: str | None, *, force_low: bool = False) -> tuple[str, str, str] | None:
    canon = canonical_model('AGY', model)
    if not isinstance(canon, str) or not (m := _AGY_TIER_SUFFIX.fullmatch(canon.strip())):
        return None
    family, orig_effort = m.group(1), m.group(2)
    effort = 'low' if force_low else orig_effort
    return (family, effort, f'{family}-{effort}')


def supports_low_effort(model: str | None, catalog: list[dict] | None = None) -> bool:
    if not isinstance(model, str) or not model.strip():
        return False
    if catalog:
        entry = _catalog_entry(catalog, model.strip())
        if entry is not None:
            return 'low' in (entry.get('efforts') or [])
    return True


def _normalize_override(val: str | None) -> str:
    s = str(val or '').strip()
    return 'follow' if not s or s.lower() == 'follow' else s


def _clamp_effort(desired: str | None, supported: list[str] | tuple[str, ...]) -> str | None:
    if not supported:
        return None
    if not desired:
        return None
    d = str(desired).strip().lower()
    if d in supported:
        return d
    if d in VALID_EFFORTS:
        d_idx = VALID_EFFORTS.index(d)
        lower_ok = [e for e in supported if e in VALID_EFFORTS and VALID_EFFORTS.index(e) <= d_idx]
        if lower_ok:
            return max(lower_ok, key=lambda e: VALID_EFFORTS.index(e))
    return supported[-1]


def agy_models_cache_path() -> Path:
    override = os.environ.get('SECONDLOOK_AGY_MODELS_CACHE', '').strip()
    if override:
        return Path(override)
    base = Path(os.environ.get('LOCALAPPDATA') or (HOME / 'AppData' / 'Local'))
    return base / 'SecondLook' / 'agy_models_cache.json'


def save_agy_models_cache(models: list[dict]) -> None:
    if not isinstance(models, list) or not models:
        return
    clean: list[dict] = []
    seen: set[str] = set()
    for item in models:
        if not isinstance(item, dict):
            continue
        mid = str(item.get('id') or '').strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        name = str(item.get('name') or mid).strip() or mid
        effs = [str(e).strip().lower() for e in (item.get('efforts') or []) if str(e).strip().lower() in VALID_EFFORTS]
        effs = sorted(dict.fromkeys(effs), key=lambda e: VALID_EFFORTS.index(e))
        clean.append({'id': mid, 'name': name, 'efforts': effs})
    if not clean:
        return
    target = agy_models_cache_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix('.tmp')
        tmp.write_text(json.dumps({'models': clean, 'updated_at': time.time()}, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, target)
    except OSError:
        pass


def list_agy_models() -> list[dict]:
    """Read locally discovered AGY model catalog cache (empty until first runtime discovery)."""
    try:
        cache_path = agy_models_cache_path()
        if not cache_path.is_file():
            return []
        data = json.loads(cache_path.read_text(encoding='utf-8'))
        raw_models = data.get('models') if isinstance(data, dict) else data
        if not isinstance(raw_models, list):
            return []
        out: list[dict] = []
        seen: set[str] = set()
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            mid = str(item.get('id') or '').strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            name = str(item.get('name') or mid).strip() or mid
            effs = [str(e).strip().lower() for e in (item.get('efforts') or []) if str(e).strip().lower() in VALID_EFFORTS]
            effs = sorted(dict.fromkeys(effs), key=lambda e: VALID_EFFORTS.index(e))
            out.append({'id': mid, 'name': name, 'efforts': effs})
        return out
    except (OSError, ValueError, TypeError):
        return []


def default_agy_models() -> list[dict]:
    return list_agy_models()


_CODEX_MODELS_CACHE: dict[str, tuple[int, int, list[dict]]] = {}


def list_codex_models(codex_profile: str | None = None) -> list[dict]:
    """Read local Codex models_cache.json safely with mtime+size cache (no hardcoded fallback model IDs)."""
    fallback: list[dict] = []
    cache_key = ''
    try:
        cache_path = codex_home(codex_profile) / 'models_cache.json'
        cache_key = os.path.normcase(str(cache_path))
        if not cache_path.is_file():
            _CODEX_MODELS_CACHE.pop(cache_key, None)
            return fallback
        st = cache_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        cached = _CODEX_MODELS_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            return [{'id': m['id'], 'name': m['name'], 'efforts': list(m['efforts'])} for m in cached[2]]
        data = json.loads(cache_path.read_text(encoding='utf-8'))
        raw_models = data.get('models') if isinstance(data, dict) else data
        if not isinstance(raw_models, list):
            _CODEX_MODELS_CACHE.pop(cache_key, None)
            return fallback
        out: list[dict] = []
        seen: set[str] = set()
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            slug = str(item.get('slug') or item.get('id') or item.get('model') or '').strip()
            if not slug or slug in seen or 'qwen' in slug.lower():
                continue
            seen.add(slug)
            name = str(item.get('display_name') or item.get('name') or slug).strip() or slug
            raw_levels = item.get('supported_reasoning_levels') or []
            effs: list[str] = []
            for lv in raw_levels:
                ev = lv.get('effort') if isinstance(lv, dict) else (lv if isinstance(lv, str) else '')
                ev_s = str(ev or '').strip().lower()
                if ev_s in VALID_EFFORTS and ev_s not in effs:
                    effs.append(ev_s)
            effs.sort(key=lambda e: VALID_EFFORTS.index(e))
            out.append({'id': slug, 'name': name, 'efforts': effs})
        if out:
            _CODEX_MODELS_CACHE[cache_key] = (sig[0], sig[1], out)
            return [{'id': m['id'], 'name': m['name'], 'efforts': list(m['efforts'])} for m in out]
        _CODEX_MODELS_CACHE.pop(cache_key, None)
        return fallback
    except (OSError, ValueError, TypeError, RuntimeError):
        if cache_key:
            _CODEX_MODELS_CACHE.pop(cache_key, None)
        return fallback


def _catalog_entry(catalog: list[dict] | None, model_id: str | None) -> dict | None:
    if not catalog or not model_id:
        return None
    for item in catalog:
        if isinstance(item, dict) and item.get('id') == model_id:
            return item
    return None


def resolve_agy_model_effort(
    session_model: str | None,
    override_model: str = 'follow',
    override_effort: str = 'follow',
    catalog: list[dict] | None = None,
) -> tuple[str | None, str | None, str]:
    """Resolve AGY (family, effort, label) honoring 'follow' and clamping unsupported thought levels."""
    om = _normalize_override(override_model)
    oe = _normalize_override(override_effort).lower()
    cat = catalog if catalog else default_agy_models()
    split = split_agy_model(session_model, force_low=False)
    if om == 'follow':
        if split:
            family, sess_eff, _ = split
        else:
            canon = canonical_model('AGY', session_model)
            family = str(canon).strip() if canon else None
            sess_eff = None
    else:
        ov_split = split_agy_model(om, force_low=False)
        family = ov_split[0] if ov_split else om
        sess_eff = ov_split[1] if ov_split else (split[1] if split else 'high')
    if not family:
        return None, None, ''
    entry = _catalog_entry(cat, family)
    supported = list(entry.get('efforts') or []) if entry is not None else list(VALID_EFFORTS)
    if oe == 'follow':
        desired = sess_eff if sess_eff is not None else (split[1] if split else ('high' if supported else None))
    else:
        desired = oe
    eff = _clamp_effort(desired, supported) if supported else None
    label = f'{family}-{eff}' if eff else family
    return family, eff, label


def resolve_codex_model_effort(
    session_model: str | None,
    override_model: str = 'follow',
    override_effort: str = 'follow',
    catalog: list[dict] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve Codex (model, effort) honoring 'follow' (None effort omits API field) and clamping unsupported levels."""
    om = _normalize_override(override_model)
    oe = _normalize_override(override_effort).lower()
    cat = catalog if catalog else list_codex_models()
    model = str(session_model or '').strip() or None if om == 'follow' else om
    if not model:
        return None, None
    if oe == 'follow':
        return model, None
    entry = _catalog_entry(cat, model)
    supported = list(entry.get('efforts') or []) if entry is not None else list(VALID_EFFORTS)
    if not supported:
        return model, None
    return model, _clamp_effort(oe, supported)


def codex_cli_path() -> str:
    search_path = os.pathsep.join(d for d in os.get_exec_path() if d and Path(d).is_absolute())
    candidates = [
        Path(x) for x in (
            os.environ.get('CODEX_APP_RUNTIME_CLI_PATH', ''),
            shutil.which('codex.exe', path=search_path) or '',
        ) if x
    ]
    candidates.extend(
        (HOME / 'AppData/Roaming/npm/node_modules/@openai/codex/node_modules/@openai').glob(
            'codex-win32-x64/vendor/*/bin/codex.exe'
        )
    )
    for p in candidates:
        if p.is_absolute() and p.is_file() and p.name.lower() == 'codex.exe':
            return str(p)
    raise ValueError('未找到 Windows 版 Codex CLI。')


def agy_cli_path() -> str:
    search_path = os.pathsep.join(d for d in os.get_exec_path() if d and Path(d).is_absolute())
    candidates = [
        Path(x) for x in (
            os.environ.get('SECONDLOOK_AGY_CLI_PATH', ''),
            str(HOME / '.local/bin/agy.exe'),
            str(HOME / 'AppData/Local/agy/bin/agy.exe'),
            shutil.which('agy.exe', path=search_path) or '',
        ) if x
    ]
    for p in candidates:
        if p.is_absolute() and p.is_file() and p.name.lower() == 'agy.exe':
            return str(p)
    raise ValueError('未找到 AGY CLI。')


def clean_child_env(
    codex_home_override: Path | str | None = None,
    *,
    agy_home_override: Path | str | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    for name in list(env):
        if name.startswith('CODEX_') or name in ('OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY'):
            env.pop(name, None)
    if os.name == 'nt' and not any(k.lower() in ('http_proxy', 'https_proxy', 'all_proxy') for k in env):
        from urllib.request import getproxies_registry
        proxies = getproxies_registry()
        for protocol in ('http', 'https'):
            val = proxies.get(protocol, '')
            if re.fullmatch(r'https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}/?', val, re.I):
                env[protocol.upper() + '_PROXY'] = val
    if codex_home_override is not None:
        env['CODEX_HOME'] = str(codex_home_override)
    if agy_home_override is not None:
        env['USERPROFILE'] = str(agy_home_override)
        env['HOME'] = str(agy_home_override)
    env['MUTUAL_WAKE_ACTIVE'] = '1'
    return env


_MD_ESCAPE_RE = re.compile(r'\\([\\`*_{}\[\]()#+\-.!>~|])')
_MD_LINK_RE = re.compile(r'!?\[([^\]]+)\]\([^)]+\)')
_MD_BOLD_RE = re.compile(r'\*\*([^*\n]+?)\*\*')
_MD_UNDER_BOLD_RE = re.compile(r'__([^_\n]+?)__')
_MD_STRIKE_RE = re.compile(r'~~([^~\n]+?)~~')
_MD_CODE_RE = re.compile(r'`([^`\n]+?)`')
_MD_ITALIC_STAR_RE = re.compile(r'(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)')
_MD_HEADING_RE = re.compile(r'^#{1,6}\s+')
_MD_QUOTE_RE = re.compile(r'^>\s+')


def normalize_display_title(text: str) -> str:
    """Normalize a stored Codex/AGY title to single-line plain text matching desktop UI rendering."""
    if not isinstance(text, str) or not text:
        return ''
    s = re.sub(r'\\\r?\n', ' ', text)
    s = re.sub(r'[\r\n\t]+', ' ', s)
    s = _MD_ESCAPE_RE.sub(r'\1', s)
    s = _MD_LINK_RE.sub(r'\1', s)
    for _ in range(2):
        prev = s
        s = _MD_BOLD_RE.sub(r'\1', s)
        s = _MD_UNDER_BOLD_RE.sub(r'\1', s)
        s = _MD_STRIKE_RE.sub(r'\1', s)
        s = _MD_CODE_RE.sub(r'\1', s)
        s = _MD_ITALIC_STAR_RE.sub(r'\1', s)
        if s == prev:
            break
    s = s.lstrip()
    s = _MD_HEADING_RE.sub('', s)
    s = _MD_QUOTE_RE.sub('', s)
    return re.sub(r'\s+', ' ', s).strip()


@contextmanager
def _open_ro(db: Path):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=1)) as con:
        con.execute('pragma query_only=1')
        yield con


def _codex_names(selected: str | None = None, codex_profile: str | None = None) -> dict[str, str]:
    names: dict[str, str] = {}
    base = codex_home(codex_profile)
    idx = base / 'session_index.jsonl'
    if idx.exists():
        with idx.open(encoding='utf8', errors='replace') as stream:
            for line in stream:
                try:
                    info = json.loads(line)
                    if isinstance(info.get('id'), str) and isinstance(info.get('thread_name'), str):
                        names[info['id']] = info['thread_name']
                except ValueError:
                    continue
    db = base / 'state_5.sqlite'
    if db.is_file():
        with _open_ro(db) as con:
            if any(col[1] == 'name' for col in con.execute('pragma table_info(threads)')):
                for uid, name in con.execute("select id,name from threads where archived=0 and trim(name)<>''"):
                    names[uid] = name
                if (selected and len(selected) <= 64 and selected not in NEW_CHAT
                        and selected != '未命名' and not selected.endswith(('...', '…'))):
                    for uid, in con.execute(
                        "select id from threads where archived=0 and coalesce(trim(name),'')='' and title=? collate binary",
                        (selected,),
                    ):
                        names.setdefault(uid, selected)
    return names


def _codex_unnamed_titles(codex_profile: str | None = None) -> dict[str, str]:
    """Return active Codex threads that lack a display name, keyed by id -> raw title."""
    titles: dict[str, str] = {}
    db = codex_home(codex_profile) / 'state_5.sqlite'
    if not db.is_file():
        return titles
    try:
        with _open_ro(db) as con:
            cols = {col[1] for col in con.execute('pragma table_info(threads)')}
            if 'title' not in cols:
                return titles
            where_name = " and coalesce(trim(name),'')=''" if 'name' in cols else ''
            for uid, raw_title in con.execute(
                f"select id, title from threads where archived=0{where_name} and title is not null and trim(title)<>''"
            ):
                if isinstance(uid, str) and isinstance(raw_title, str):
                    titles[uid] = raw_title
    except sqlite3.Error:
        return titles
    return titles


def _build_codex_match(uid: str, title: str, codex_profile: str | None) -> dict | None:
    if not ID_RE.fullmatch(uid):
        return None
    try:
        path, cwd, model = find_record_path('Codex', uid, codex_profile)
    except (OSError, ValueError, sqlite3.Error):
        return None
    return dict(provider='Codex', id=uid, title=title, path=str(path), cwd=cwd, model=model, profile=codex_account(codex_profile))


def _resolve_unique_codex_hits(candidate_uids: list[str], title: str, codex_profile: str | None) -> tuple[dict | None, bool]:
    """Validate candidate Codex uids against active local records; return (match, ambiguous)."""
    seen: set[str] = set()
    valid: list[dict] = []
    for uid in candidate_uids:
        if uid in seen:
            continue
        seen.add(uid)
        built = _build_codex_match(uid, title, codex_profile)
        if built is not None:
            valid.append(built)
            if len(valid) > 1:
                return None, True
    if len(valid) == 1:
        return valid[0], False
    return None, False


def _agy_meta(con: sqlite3.Connection, uid: str, *, allow_subagent: bool = False) -> tuple[str, str, str | None] | None:
    """Resolve AGY (title, workspace_uris, parent_id) across top-level summaries and official conversation_parents."""
    filt = '' if allow_subagent else " and coalesce(parent_conversation_id,'')='' and coalesce(nesting_depth,0)=0"
    row = con.execute(f'select title, workspace_uris from conversation_summaries where conversation_id=?{filt}', (uid,)).fetchone()
    if row:
        return str(row[0] or '').strip(), str(row[1] or ''), None
    try:
        side = con.execute(
            """select cp.parent_id, cs.title, cs.workspace_uris,
                      (select title from conversations_fts
                       where conversation_id=cp.conversation_id and title is not null and trim(title)<>'' limit 1)
               from conversation_parents cp
               left join conversation_summaries cs on cs.conversation_id=cp.parent_id
               where cp.conversation_id=?""",
            (uid,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if not side or not side[0]:
        return None
    parent_id, parent_title, ws, fts_title = str(side[0]).strip(), str(side[1] or '').strip(), str(side[2] or ''), str(side[3] or '').strip()
    return (fts_title or (f'{parent_title} (Side)' if parent_title else '')), ws, parent_id


def find_record_path(provider: str, uid: str, codex_profile: str | None = None) -> tuple[Path, str | None, str | None]:
    """Return (transcript_path, workspace_root, recorded_model) for a unique conversation id."""
    if provider not in PROVIDERS or not ID_RE.fullmatch(uid):
        raise ValueError('无效的会话标识。')
    base = provider_home(provider, codex_profile)
    codex = provider == 'Codex'
    db = base / ('state_5.sqlite' if codex else 'conversation_summaries.db')
    if not db.is_file():
        raise ValueError('未找到本地会话索引。')
    with _open_ro(db) as con:
        if codex:
            row = con.execute(
                'select cwd,rollout_path,model,model_provider from threads where id=? and archived=0',
                (uid,),
            ).fetchone()
            if not row or row[3] != 'openai' or not local_workspace(row[0]) or not local_workspace(row[1]):
                raise ValueError('未找到有效的 Codex 会话记录。')
            path = Path(row[1].removeprefix('\\\\?\\')).resolve(strict=True)
            if not path.is_relative_to((base / 'sessions').resolve()):
                raise ValueError('会话日志超出账号目录边界。')
            return path, _normalize_root(row[0]), canonical_model('Codex', row[2])
        meta = _agy_meta(con, uid, allow_subagent=True)
        if not meta:
            raise ValueError('未找到有效的 AGY 会话记录。')
        raw_ws = meta[1]
        cwd: str | None = None
        if isinstance(raw_ws, str) and raw_ws.strip():
            try:
                roots = json.loads(raw_ws)
                if isinstance(roots, list):
                    valid_root = next((r for r in roots if local_workspace(r)), None)
                    if valid_root:
                        cwd = _normalize_root(valid_root)
            except (ValueError, OSError, RuntimeError):
                cwd = None
        path = (base / 'brain' / uid / '.system_generated/logs/transcript.jsonl').resolve(strict=True)
        if not path.is_relative_to((base / 'brain' / uid).resolve()):
            raise ValueError('AGY 会话日志越界。')
        return path, cwd, None


def model_for(provider: str, uid: str, codex_profile: str | None = None, *, _allow_parent_fallback: bool = True) -> str:
    path, _, model = find_record_path(provider, uid, codex_profile)
    if provider == 'AGY':
        with path.open('rb') as f:
            f.seek(max(f.seek(0, 2) - 4 * 1024 * 1024, 0))
            for line in reversed(f.readlines()):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get('source') == 'MODEL' and row.get('model'):
                    model = canonical_model('AGY', row['model'])
                    break
        if (not isinstance(model, str) or not model) and _allow_parent_fallback:
            db = provider_home('AGY') / 'conversation_summaries.db'
            if db.is_file():
                try:
                    with _open_ro(db) as con:
                        meta = _agy_meta(con, uid)
                        if meta and meta[2] and ID_RE.fullmatch(meta[2]):
                            model = model_for('AGY', meta[2], _allow_parent_fallback=False)
                except (OSError, ValueError, sqlite3.Error):
                    pass
    if not isinstance(model, str) or not model or 'qwen' in model.lower():
        raise ValueError('无法核实原会话模型。')
    return model


_AGY_VIEW_TIME_RE = re.compile(r'last_user_view_time:\{seconds:(\d+)(?:\s+nanos:(\d+))?\}')


def _agy_last_view_ts(base: Path, uid: str) -> float:
    ann = base / 'annotations' / f'{uid}.pbtxt'
    try:
        if not ann.is_file():
            return 0.0
        txt = ann.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return 0.0
    m = _AGY_VIEW_TIME_RE.search(txt)
    if not m:
        return 0.0
    return float(int(m.group(1))) + float(int(m.group(2) or 0)) / 1e9


def _build_agy_match(uid: str, title: str) -> dict | None:
    if not ID_RE.fullmatch(uid):
        return None
    try:
        path, cwd, _ = find_record_path('AGY', uid)
        model = model_for('AGY', uid)
    except (OSError, ValueError, sqlite3.Error):
        return None
    return dict(provider='AGY', id=uid, title=title, path=str(path), cwd=cwd, model=model, profile=None)


def _disambiguate_exact_agy_hits(base: Path, db_path: Path, candidate_ids: list[str], title: str) -> dict | None:
    valid: list[tuple[dict, float]] = []
    for uid in candidate_ids:
        built = _build_agy_match(uid, title)
        if built is None:
            continue
        try:
            mtime = Path(built['path']).stat().st_mtime
        except OSError:
            mtime = 0.0
        valid.append((built, mtime))
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0][0]
    meta_by_id: dict[str, tuple[int, str]] = {}
    try:
        with _open_ro(db_path) as con:
            cols = {r[1] for r in con.execute('pragma table_info(conversation_summaries)')}
            has_status = 'status' in cols
            has_luit = 'last_user_input_time' in cols
            if has_status or has_luit:
                ph = ','.join('?' for _ in candidate_ids)
                sel = ['conversation_id']
                sel.append('status' if has_status else "''")
                sel.append('last_user_input_time' if has_luit else "''")
                for cid, st, luit in con.execute(
                    f"select {', '.join(sel)} from conversation_summaries where conversation_id in ({ph})",
                    tuple(candidate_ids),
                ):
                    meta_by_id[str(cid)] = (1 if str(st or '') == 'CASCADE_RUN_STATUS_RUNNING' else 0, str(luit or ''))
    except sqlite3.Error:
        pass
    def _rank(item: tuple[dict, float]) -> tuple[float, int, str, float]:
        built, mtime = item
        uid = built['id']
        running, luit = meta_by_id.get(uid, (0, ''))
        return (_agy_last_view_ts(base, uid), running, luit, mtime)
    best = max(valid, key=_rank)
    return best[0]


def match_live_thread(provider: str, page: str, codex_profile: str | None = None, session_id: str | None = None) -> dict | None:
    """Uniquely match a live desktop sidebar title (or AGY conversation id) to a local conversation."""
    target = page.strip() if isinstance(page, str) else ''
    req_uid = session_id.strip().lower() if isinstance(session_id, str) else ''
    if provider not in PROVIDERS:
        return None
    if not target and not (provider == 'AGY' and req_uid):
        return None
    if provider == 'Codex' and target in NEW_CHAT:
        return None
    if provider == 'Codex':
        names = _codex_names(target, codex_profile)
        # Tier 1: exact raw name match
        exact_uids = [uid for uid, name in names.items() if name == target]
        hit, ambiguous = _resolve_unique_codex_hits(exact_uids, target, codex_profile)
        if hit is not None or ambiguous:
            return hit
        # Tier 2: Markdown/whitespace-normalized exact match
        norm_target = normalize_display_title(target)
        if norm_target:
            norm_uids = [uid for uid, name in names.items() if normalize_display_title(name) == norm_target]
            hit, ambiguous = _resolve_unique_codex_hits(norm_uids, target, codex_profile)
            if hit is not None or ambiguous:
                return hit
        # Tier 3: unique prefix fallback (including unnamed threads.title)
        if not norm_target:
            return None
        is_ell = norm_target.endswith(('...', '…'))
        ell_prefix = norm_target.rstrip('.…').strip() if is_ell else ''
        allow_long = len(norm_target) >= 40 and not is_ell
        allow_ell = is_ell and len(ell_prefix) >= 12
        if not allow_long and not allow_ell:
            return None
        pool = dict(names)
        for uid, raw_title in _codex_unnamed_titles(codex_profile).items():
            pool.setdefault(uid, raw_title)
        norm_pool = [(uid, normalize_display_title(val)) for uid, val in pool.items()]
        if allow_long:
            prefix48 = norm_target[:48]
            long_uids = [
                uid for uid, cn in norm_pool
                if cn and (cn.startswith(prefix48) or (len(cn) >= 40 and norm_target.startswith(cn)))
            ]
            hit, ambiguous = _resolve_unique_codex_hits(long_uids, target, codex_profile)
            if hit is not None or ambiguous:
                return hit
        if allow_ell:
            ell_uids = [uid for uid, cn in norm_pool if cn and cn.startswith(ell_prefix)]
            hit, ambiguous = _resolve_unique_codex_hits(ell_uids, target, codex_profile)
            if hit is not None or ambiguous:
                return hit
        return None
    base = provider_home('AGY')
    db = base / 'conversation_summaries.db'
    if not db.is_file():
        return None
    if req_uid:
        if not ID_RE.fullmatch(req_uid):
            return None
        with _open_ro(db) as con:
            meta = _agy_meta(con, req_uid)
        return _build_agy_match(req_uid, meta[0] or target) if meta else None
    with _open_ro(db) as con:
        rows = con.execute(
            """select conversation_id, title from conversation_summaries
               where coalesce(parent_conversation_id,'')='' and coalesce(nesting_depth,0)=0
                 and title is not null and trim(title)<>''"""
        ).fetchall()
    exact_hits = [u for u, t in rows if t == target]
    if len(exact_hits) == 1:
        return _build_agy_match(exact_hits[0], target)
    if len(exact_hits) > 1:
        return _disambiguate_exact_agy_hits(base, db, exact_hits, target)
    hits: list[str] = []
    if len(target) >= 40:
        prefix = target[:48]
        hits = [u for u, t in rows if t.startswith(prefix) or (len(t) >= 40 and target.startswith(t))]
    if not hits and target.endswith(('...', '…')):
        prefix = target.rstrip('.…').strip()
        if len(prefix) >= 12:
            hits = [u for u, t in rows if t.startswith(prefix)]
    if len(hits) != 1:
        return None
    return _build_agy_match(hits[0], target)


def match_live_thread_for_mirror(provider: str, page: str) -> dict | None:
    """Resolve a peer-side local session for remote mirror, scanning Codex profiles if default misses."""
    if provider != 'Codex':
        return match_live_thread(provider, page)
    hit = match_live_thread('Codex', page)
    if hit is not None:
        return hit
    matches: list[dict] = []
    seen_ids: set[str] = set()
    for prof in codex_profiles():
        if prof == '.codex':
            continue
        found = match_live_thread('Codex', page, prof)
        if found is not None and found['id'] not in seen_ids:
            seen_ids.add(found['id'])
            matches.append(found)
            if len(matches) > 1:
                return None
    return matches[0] if len(matches) == 1 else None


def codex_profiles() -> list[str]:
    """Return validated .codex / .codex-* profile directory names under HOME."""
    found: list[str] = []
    try:
        for p in sorted(HOME.glob('.codex*')):
            if not p.is_dir():
                continue
            acct = codex_account(p.name)
            if acct and acct not in found:
                found.append(acct)
    except (OSError, RuntimeError):
        return found
    return found


def discover_recent_sessions(max_age_s: float = 1800.0, limit: int = 8) -> list[dict]:
    """Read-only discovery of recent interactive AGY and Codex sessions for restart resume."""
    if max_age_s <= 0 or limit <= 0:
        return []
    cutoff = time.time() - float(max_age_s)
    items_by_key: dict[tuple[str, str], dict] = {}

    # 1. AGY top-level titled sessions
    agy_db = provider_home('AGY') / 'conversation_summaries.db'
    if agy_db.is_file():
        try:
            with _open_ro(agy_db) as con:
                rows = con.execute(
                    """select conversation_id, title from conversation_summaries
                       where coalesce(parent_conversation_id,'')='' and coalesce(nesting_depth,0)=0
                         and title is not null and trim(title)<>''"""
                ).fetchall()
                try:
                    rows += con.execute(
                        """select cp.conversation_id,
                                  coalesce(nullif(trim((select title from conversations_fts
                                                        where conversation_id=cp.conversation_id and title is not null and trim(title)<>'' limit 1)), ''),
                                           case when trim(coalesce(cs.title,''))<>'' then trim(cs.title) || ' (Side)' else '' end)
                           from conversation_parents cp
                           left join conversation_summaries cs on cs.conversation_id=cp.parent_id"""
                    ).fetchall()
                except sqlite3.OperationalError:
                    pass
        except sqlite3.Error:
            rows = []
        for uid, raw_title in rows:
            if not isinstance(uid, str) or not ID_RE.fullmatch(uid):
                continue
            title = str(raw_title or '').strip()
            if not title:
                continue
            try:
                path, cwd, _ = find_record_path('AGY', uid)
                mtime = path.stat().st_mtime
                if mtime < cutoff:
                    continue
                model = model_for('AGY', uid)
            except (OSError, ValueError, sqlite3.Error):
                continue
            items_by_key[('AGY', uid)] = {
                'provider': 'AGY', 'id': uid, 'title': title,
                'path': str(path), 'cwd': cwd, 'model': model, 'profile': None,
                'mtime': mtime,
            }

    # 2. Codex non-archived interactive sessions across all local profiles
    for prof in codex_profiles():
        db = codex_home(prof) / 'state_5.sqlite'
        if not db.is_file():
            continue
        try:
            with _open_ro(db) as con:
                cols = {r[1] for r in con.execute('pragma table_info(threads)')}
                sel_name = "name" if 'name' in cols else "''"
                sel_title = "title" if 'title' in cols else "''"
                sel_src = "source" if 'source' in cols else "''"
                rows = con.execute(
                    f"select id, {sel_name}, {sel_title}, {sel_src} from threads "
                    "where archived=0 and model_provider='openai'"
                ).fetchall()
        except sqlite3.Error:
            continue
        for uid, raw_name, raw_title, raw_src in rows:
            if not isinstance(uid, str) or not ID_RE.fullmatch(uid):
                continue
            name_s = str(raw_name or '').strip()
            title_s = str(raw_title or '').strip()
            src_s = str(raw_src or '').strip()
            if src_s.startswith('{') or 'subagent' in src_s.lower():
                continue
            if src_s.lower() == 'exec' and not name_s:
                continue
            eff_title = name_s or title_s
            if not eff_title or eff_title in NEW_CHAT:
                continue
            try:
                path, cwd, model = find_record_path('Codex', uid, prof)
                mtime = path.stat().st_mtime
                if mtime < cutoff or not model:
                    continue
            except (OSError, ValueError, sqlite3.Error):
                continue
            key = ('Codex', uid)
            prev = items_by_key.get(key)
            if prev is None or mtime > prev['mtime']:
                items_by_key[key] = {
                    'provider': 'Codex', 'id': uid, 'title': eff_title,
                    'path': str(path), 'cwd': cwd, 'model': model, 'profile': prof,
                    'mtime': mtime,
                }

    ranked = sorted(items_by_key.values(), key=lambda x: -float(x.get('mtime') or 0.0))
    return ranked[:limit]
