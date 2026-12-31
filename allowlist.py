"""Private, fail-closed sender policy. No MCP management surface."""
from datetime import date, datetime, timezone
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from uuid import uuid4


def now():
    return datetime.now(timezone.utc).isoformat()


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Timezone required')
    return parsed


def address(value):
    # ASCII addresses only: Unicode homographs never normalize into an approval.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value):
        raise ValueError('Use one ASCII email address')
    local, domain = value.rsplit('@', 1)
    if len(local) > 64 or len(domain) > 253 or '..' in local or local.startswith('.') or local.endswith('.') or any(not p or len(p) > 63 or p.startswith('-') or p.endswith('-') for p in domain.split('.')):
        raise ValueError('Invalid address')
    return value.lower()


class EntryRefused(ValueError):
    """A valid-looking entry the policy won't take. The message is safe to show."""


# Domains where anyone can get an address, so a *@ entry would admit strangers.
# DMARC and DKIM only prove the domain, which is no protection there.
SHARED_DOMAINS = frozenset("""
    gmail.com googlemail.com msn.com passport.com ymail.com rocketmail.com aim.com
    icloud.com me.com mac.com privaterelay.appleid.com
    proton.me protonmail.com protonmail.ch pm.me passmail.net passmail.com passinbox.com
    fastmail.com fastmail.fm hey.com hushmail.com mail.com email.com usa.com inbox.com lycos.com
    zoho.com zohomail.com zohomail.eu mailfence.com runbox.com riseup.net disroot.org
    tuta.com tuta.io tutanota.com tutanota.de tutamail.com keemail.me
    duck.com mozmail.com simplelogin.com simplelogin.co aleeas.com slmail.me anonaddy.com anonaddy.me addy.io
    mailinator.com guerrillamail.com yopmail.com
    comcast.net xfinity.com verizon.net att.net sbcglobal.net bellsouth.net cox.net charter.net
    earthlink.net optonline.net optimum.net frontier.com frontiernet.net windstream.net juno.com netzero.net
    shaw.ca rogers.com sympatico.ca telus.net videotron.ca
    btinternet.com sky.com talktalk.net virginmedia.com ntlworld.com bigpond.com optusnet.com.au xtra.co.nz
    web.de t-online.de freenet.de posteo.de mailbox.org bluewin.ch
    orange.fr wanadoo.fr free.fr laposte.net sfr.fr libero.it virgilio.it tin.it
    telenet.be skynet.be ziggo.nl kpnmail.nl seznam.cz wp.pl o2.pl onet.pl interia.pl
    mail.ru bk.ru inbox.ru list.ru internet.ru rambler.ru ya.ru ukr.net
    qq.com foxmail.com 163.com 126.com yeah.net sina.com sohu.com aliyun.com 139.com
    naver.com hanmail.net daum.net rediffmail.com uol.com.br bol.com.br terra.com.br
    googlegroups.com groups.io substack.com users.noreply.github.com
""".split())
# Providers with a domain per country, such as yahoo.co.uk and outlook.com.br.
SHARED_BRANDS = re.compile(r'(?:yahoo|hotmail|outlook|live|gmx|aol|yandex)\.(?:(?:co|com)\.)?[a-z]{2,3}')


def shared(domain):
    return domain in SHARED_DOMAINS or SHARED_BRANDS.fullmatch(domain) is not None


def approvable(value):
    """Check a new or edited entry: one address, or *@domain for that exact domain.

    Loading a store and matching mail don't call this, so an entry made before a
    rule existed never makes the whole store unreadable.
    """
    value = address(value)
    local, domain = value.rsplit('@', 1)
    if local == '*':
        if shared(domain):
            raise EntryRefused(f'Anyone can get an address at {domain}. Add the exact address instead.')
    elif '*' in local:
        raise EntryRefused('Use * only on its own, like *@example.org')
    return value


def find_entry(entries, origin):
    """The active entry that covers a sender. An exact address wins over *@domain."""
    current = datetime.now(timezone.utc)
    active = {e['address']: e for e in entries if not e.get('expires_at') or timestamp(e['expires_at']) > current}
    if origin is None:
        return None
    domain = origin.rsplit('@', 1)[1]
    # Checked again here: a *@gmail.com saved by an earlier release stays inert.
    return active.get(origin) or (None if shared(domain) else active.get('*@' + domain))


def sender(headers):
    values = headers.get_all('From', [])
    if len(values) != 1 or values[0].defects:
        return None
    try:
        addresses = values[0].addresses
        if len(addresses) != 1:
            return None
        return address(addresses[0].addr_spec)
    except (ValueError, AttributeError):
        return None


def authenticated(headers, domain, authserv):
    # The first Authentication-Results must be the receiver's. Never scan down
    # to a matching attacker-supplied upstream header. Strict alignment is used.
    values = headers.get_all('Authentication-Results', [])
    if not authserv or not re.fullmatch(r'[A-Za-z0-9.-]+', authserv) or not values:
        return False
    value = str(values[0])
    # Remove RFC comments, including nested comments, before parsing clauses.
    for _ in range(20):
        cleaned = re.sub(r'\((?:[^()\\]|\\.)*\)', '', value)
        if cleaned == value:
            break
        value = cleaned
    if '(' in value or ')' in value:
        return False
    clauses = value.split(';')
    service = re.fullmatch(r'\s*([A-Za-z0-9.-]+)(?:\s+[1-9][0-9]*)?\s*', clauses[0])
    if not service or service[1].lower() != authserv.lower():
        return False
    for clause in clauses[1:]:
        match = re.fullmatch(r'\s*(dmarc|dkim)\s*=\s*pass\b(.*)', clause, re.I | re.S)
        if not match:
            continue
        key = 'header.from' if match[1].lower() == 'dmarc' else 'header.d'
        identities = re.findall(r'(?:^|\s)' + re.escape(key) + r'\s*=\s*(?:"([A-Za-z0-9.-]+)"|([A-Za-z0-9.-]+))(?=\s|$)', match[2], re.I)
        if len(identities) == 1 and (identities[0][0] or identities[0][1]).lower() == domain:
            return True
    return False


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate policy field')
        result[key] = value
    return result


def check_history(rows):
    if not isinstance(rows, list):
        raise ValueError('Invalid edit history')
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'time', 'change'} or row['change'] not in ('added', 'updated', 'removed', 'address_changed', 'note_changed', 'expiry_changed', 'expired'):
            raise ValueError('Invalid edit history')
        timestamp(row['time'])


# Removed entries are kept, with their history, so a removal can be undone.
REMOVED_KEPT = 100


class Allowlist:
    def __init__(self, filename):
        self.path = Path(filename)
        self.lock = threading.RLock()
        self.cached = None
        self.stamp = None

    def _check(self):
        parent = self.path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError('Policy directory must be owned and private')

    def _load(self):
        self._check()
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 4 * 1024 * 1024:
                raise ValueError('Policy file must be owned and private')
            stamp = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            if stamp == self.stamp and self.cached is not None:
                return self.cached
            data = json.load(stream, object_pairs_hook=unique_object)
        if not isinstance(data, dict) or type(data.get('version')) is not int or data.get('version') != 1 or not isinstance(data.get('entries'), list) or not isinstance(data.get('history'), list):
            raise ValueError('Invalid policy')
        check_history(data['history'])
        ids, addresses = set(), set()
        for entry in data['entries']:
            if not isinstance(entry, dict) or address(entry['address']) != entry['address'] or entry['id'] in ids or entry['address'] in addresses:
                raise ValueError('Invalid entry')
            if not isinstance(entry['id'], str) or not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', entry['id']):
                raise ValueError('Invalid entry identity')
            check_history(entry.get('edit_history', []))
            ids.add(entry['id'])
            addresses.add(entry['address'])
            timestamp(entry['added_at'])
            if entry.get('expires_at'):
                timestamp(entry['expires_at'])
            if not isinstance(entry.get('note'), str) or len(entry['note']) > 1000 or any(ord(c) < 32 for c in entry['note']) or type(entry.get('match_count')) is not int or entry['match_count'] < 0:
                raise ValueError('Invalid entry')
            if entry.get('last_matched_at'):
                timestamp(entry['last_matched_at'])
            matches = entry.get('matches', [])
            if not isinstance(matches, list) or len(matches) > 366:
                raise ValueError('Invalid match history')
            previous = ''
            for row in matches:
                if not isinstance(row, dict) or set(row) != {'date', 'count'} or type(row['count']) is not int or row['count'] < 0 or not isinstance(row['date'], str) or date.fromisoformat(row['date']).isoformat() != row['date'] or row['date'] <= previous:
                    raise ValueError('Invalid match history')
                previous = row['date']
        removed = data.get('removed', [])
        if not isinstance(removed, list) or len(removed) > REMOVED_KEPT:
            raise ValueError('Invalid removed entries')
        for entry in removed:
            if not isinstance(entry, dict) or address(entry.get('address')) != entry['address'] or not isinstance(entry.get('id'), str) or not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', entry['id']):
                raise ValueError('Invalid removed entry')
            timestamp(entry['removed_at'])
            check_history(entry.get('edit_history', []))
        self.cached, self.stamp = data, stamp
        return data

    def _save(self, data):
        self._check()
        # Verify existing file permissions and type before replacing it.
        self._load()
        fd, filename = tempfile.mkstemp(prefix='.allowlist-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(data, stream, ensure_ascii=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(filename, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            self.stamp = None
        finally:
            if os.path.exists(filename):
                os.unlink(filename)

    def list(self):
        with self.lock:
            # Return a copy so mutation cannot change the cached snapshot.
            return json.loads(json.dumps(self._load()))

    def edit(self, ident=None, changes=None, remove=False):
        with self.lock:
            data = self.list()
            changes = changes or {}
            if set(changes) - {'address', 'note', 'expires_at'}:
                raise ValueError('Unknown entry field')
            item = next((e for e in data['entries'] if e['id'] == ident), None)
            if ident and not item:
                raise KeyError('Entry not found')
            before = dict(item) if item else None
            if remove:
                data['entries'].remove(item)
            else:
                if item is None:
                    item = dict(id=str(uuid4()), added_at=now(), last_matched_at=None, match_count=0, matches=[], note='', expires_at=None)
                    data['entries'].append(item)
                item.update(changes)
                item['address'] = approvable(item.get('address'))
                if not isinstance(item['note'], str) or len(item['note']) > 1000 or any(ord(c) < 32 for c in item['note']):
                    raise ValueError('Invalid note')
                if item.get('expires_at'):
                    timestamp(item['expires_at'])
                if sum(e['address'] == item['address'] for e in data['entries']) != 1:
                    raise ValueError('Address already exists')
            # Edit history deliberately contains time and operation only.
            time = now()
            if remove:
                kinds = ['removed']
            elif before is None:
                kinds = ['added']
            else:
                kinds = [kind for field, kind in (('address', 'address_changed'), ('note', 'note_changed'), ('expires_at', 'expiry_changed'))
                         if (before.get(field) or None) != (item.get(field) or None)] or ['updated']
            events = [{'time': time, 'change': kind} for kind in kinds]
            data['history'].extend(events)
            target = before if remove else item
            target.setdefault('edit_history', []).extend(events)
            target['edit_history'] = target['edit_history'][-1000:]
            if remove:
                target['removed_at'] = time
                data['removed'] = [e for e in data.get('removed', []) if e['id'] != target['id']][-(REMOVED_KEPT - 1):] + [target]
            data['history'] = data['history'][-10000:]
            self._save(data)
            return item

    def restore(self, ident):
        """Undo a removal: the same entry returns with its matches and history."""
        with self.lock:
            data = self.list()
            removed = data.get('removed', [])
            item = next((e for e in removed if e['id'] == ident), None)
            if item is None:
                raise KeyError('Entry not found')
            if any(e['address'] == item['address'] or e['id'] == ident for e in data['entries']):
                raise ValueError('Address already exists')
            data['removed'] = [e for e in removed if e['id'] != ident]
            item.pop('removed_at', None)
            # 'added' keeps the history vocabulary readable by earlier releases.
            event = {'time': now(), 'change': 'added'}
            data['history'].append(event)
            item.setdefault('edit_history', []).append(event)
            data['entries'].append(item)
            self._save(data)
            return item

    def decision(self, raw, authserv, record=True):
        try:
            headers = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
            origin = sender(headers)
            with self.lock:
                data = self.list()
                entry = find_entry(data['entries'], origin)
                if not entry:
                    return 'sender_not_allowlisted'
                if not authenticated(headers, origin.rsplit('@', 1)[1], authserv):
                    return 'sender_not_verified'
                if record:
                    entry['match_count'] += 1
                    entry['last_matched_at'] = now()
                    day = now()[:10]
                    matches = entry.setdefault('matches', [])
                    if matches and matches[-1]['date'] == day:
                        matches[-1]['count'] += 1
                    else:
                        matches.append({'date': day, 'count': 1})
                    entry['matches'] = matches[-366:]
                    self._save(data)
                return None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.cached = self.stamp = None
            return 'sender_not_allowlisted'
