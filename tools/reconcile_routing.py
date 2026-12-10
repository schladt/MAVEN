"""Project routing projection. Only named, structured fields are evidence; never scan prose."""
import re
import unicodedata

from tools.memory.handoff import RULE_KINDS, validate_rules


_COMMON_DOMAINS = frozenset('gmail.com googlemail.com outlook.com hotmail.com live.com msn.com '
                            'icloud.com me.com mac.com yahoo.com aol.com proton.me protonmail.com'.split())
_PROVIDER_KEYS = {'thread', 'slack_conversation', 'signal_group'}
_DOMAIN = re.compile(r'(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+'
                     r'[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z', re.ASCII)


def _items(value):
    return value if isinstance(value, list) else () if value is None else (value,)


def _text(value):
    if not isinstance(value, str) or len(value) > 512 or not value.isprintable():
        return ''
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _value(kind, value):
    if kind in _PROVIDER_KEYS:
        if not isinstance(value, str) or not value.isprintable() or len(value) > 833 or value.strip() != value:
            return ''
        source, _, stable = value.partition('/')
        provider, _, account = source.partition(':')
        if (not provider or not account or not stable or len(source) > 320 or len(stable) > 512
                or any(c.isspace() for c in source)
                or kind == 'slack_conversation' and provider != 'slack'
                or kind == 'signal_group' and (provider != 'signal' or not stable.startswith('group:'))):
            return ''
        return value
    value = _text(value)
    if kind == 'email_domain':
        value = value.removeprefix('@').rstrip('.')
        if not _DOMAIN.fullmatch(value):
            return ''
    return value


def _identity(person):
    if isinstance(person, str):
        fields = (person,)
    elif isinstance(person, dict):
        fields = (value for field in ('name', 'aliases', 'email', 'emails', 'address', 'addresses')
                  for value in _items(person.get(field)))
    else:
        return
    for value in fields:
        mailbox = re.fullmatch(r'([^<>]+?)\s*<([^<>\s@]+@[^<>\s@]+)>', value) if isinstance(value, str) else None
        if mailbox:
            yield mailbox[1].strip()
            yield mailbox[2]
        else:
            yield value


def derive_rules(records):
    """Return bounded, explainable rules plus the count of unusable inputs (never their content)."""
    rules, owners, contacts = set(), set(), []
    override_id, skipped = None, 0

    def add(key, kind, raw, mode='include', *, explicit=False):
        nonlocal skipped
        value = _value(kind, raw)
        if not value:
            if explicit:
                raise ValueError('invalid explicit routing selector')
            skipped += 1
            return
        if mode == 'include' and kind == 'email_domain' and value in _COMMON_DOMAINS:
            skipped += 1
            return
        rules.add((kind, value, mode, key))

    def contact(key, person, *, participant=False):
        nonlocal skipped
        names = tuple(_identity(person))
        if not names:
            skipped += 1
            return
        info = person if isinstance(person, dict) else {}
        if info.get('is_owner') is True or info.get('role') == 'owner':
            owners.update(_text(v) for v in names)
            return
        # A later brief or pointer account can identify this contact as the owner.
        # Delay this contact's domains/organizations too, not just their name rule.
        contacts.append((key, names, _items(info.get('domains', info.get('domain'))),
                         _items(info.get('organization')), participant))

    def organization(key, org):
        if isinstance(org, dict):
            add(key, 'organization', org.get('name'))
            for alias in _items(org.get('aliases')):
                add(key, 'organization', alias)
            for domain in _items(org.get('domains', org.get('domain'))):
                add(key, 'email_domain', domain)
        else:
            add(key, 'organization', org)

    for record in records:
        key, data = record['id'], record['data']
        if data.get('state') in ('retired', 'archived', 'superseded') or data.get('active') is False:
            continue
        if record['kind'] == 'brief':
            for owner in (*_items(data.get('owner')), *_items(data.get('owners'))):
                owners.update(_text(v) for v in _identity(owner))
            for field in ('people', 'contacts'):
                for person in _items(data.get(field)):
                    contact(key, person)
            for org in _items(data.get('organizations')):
                organization(key, org)
            for phrase in _items(data.get('meeting_titles')):
                add(key, 'meeting_title', phrase)
            continue
        entity_type = data.get('type')
        if entity_type in ('person', 'contact'):
            contact(key, data)
        elif entity_type == 'organization':
            organization(key, data)
        elif entity_type == 'routing-rules':
            if override_id is not None:
                raise ValueError('multiple active routing-rules records')
            override_id = key
            for mode in ('include', 'exclude'):
                fields = data.get(mode, {})
                if not isinstance(fields, dict) or not fields.keys() <= RULE_KINDS:
                    raise ValueError('invalid routing-rules fields')
                for kind, values in fields.items():
                    if not isinstance(values, list):
                        raise ValueError('routing-rules selectors must be lists')
                    for value in values:
                        add(key, kind, value, mode, explicit=True)
        elif entity_type == 'comms-pointer':
            source, thread, conversation = data.get('source'), data.get('thread_id'), data.get('conversation')
            if not isinstance(source, str):
                skipped += 1
                continue
            provider, _, account = source.partition(':')
            if '@' in account:
                owners.add(_text(account))
            if isinstance(thread, str) and thread:
                add(key, 'thread', source + '/' + thread)
            if provider == 'slack':
                if not conversation and isinstance(thread, str) and thread.count(':') == 2:
                    _, conversation, _ = thread.split(':')
                if isinstance(conversation, str) and re.fullmatch(r'[CDG][A-Za-z0-9]+', conversation):
                    add(key, 'slack_conversation', source + '/' + conversation)
            if provider == 'signal' and isinstance(conversation, str) and conversation.startswith('group:'):
                add(key, 'signal_group', source + '/' + conversation)
            participants = data.get('participants')
            if isinstance(participants, list):
                if len(participants) <= 2 and provider not in ('slack', 'anarlog') and not (
                        provider == 'signal' and isinstance(conversation, str) and conversation.startswith('group:')):
                    for participant in participants:
                        contact(key, participant, participant=True)
                elif participants:
                    skipped += len(participants)
    for key, names, domains, organizations, participant in contacts:
        if any(_text(value) in owners for value in names):
            continue
        for value in names:
            add(key, 'person', value)
            if not participant and isinstance(value, str) and value.count('@') == 1 and not any(c.isspace() for c in value):
                add(key, 'email_domain', value.partition('@')[2])
        if participant:  # Participation is weak person evidence, not ownership of an entire domain or organization.
            continue
        for domain in domains:
            add(key, 'email_domain', domain)
        for org in organizations:
            add(key, 'organization', org)
    result = [dict(kind=kind, value=value, mode=mode, record_id=key) for kind, value, mode, key in sorted(rules)
              if not (mode == 'include' and kind == 'person' and value in owners)]
    validate_rules(result)  # Never silently truncate or publish partial coverage.
    return result, skipped
