"""Pure opportunity validation and presentation; no I/O or inferred facts.

validate accepts only visible fragments keyed by cited source ID. prepare returns
copies, merges conservative duplicates and ranks only offer slots. rows returns
plain values (the UI must escape them); links come only from source metadata.
summary returns display lines counting extracted offers after prepare, not jobs
known to exist in the world. Delivery callers must prepare before fingerprints.
"""
import re
import unicodedata

FIELDS = {'company': 160, 'position': 200, 'offer': 600, 'stages': 300,
          'application': 300, 'agency': 300}
DECISIONS = {'shortlist': 'Стоит откликнуться', 'clarify': 'Сначала уточнить',
             'reserve': 'Низкий приоритет'}
INSTRUCTIONS = (
    ' Для project/vacancy всегда заполняй opportunity: {decision:"shortlist|clarify|reserve",'
    'reason:"обоснование оценки до 400 символов",evidence:{source_id:"цитируемый ID",'
    'company:"",position:"",offer:"",stages:"",application:"",agency:""}}. '
    'Все evidence поля — дословные выдержки из одного видимого фрагмента source_id; '
    'company до 160, position до 200, offer до 600, остальные до 300 символов. '
    'Не меняй слова и пунктуацию; неизвестное — пустая строка; без URL. '
    'Не выводи название компании из домена или контакта. Если точной цитаты нет, '
    'оставь поле пустым и сохрани саму подходящую находку. '
    'Рекомендацию оцени по промпту владельца, не применяй критерии агентства к другим темам. '
    'shortlist: подтверждённое соответствие и простой отбор; clarify: сначала уточнить '
    'неизвестные условия/этапы; reserve: низкий приоритет или риски. '
    'Неизвестные этапы не означают короткий отбор. reason — оценка, не проверенный факт.'
)


# Diagnostics contain only validator-owned tokens, never source/model text.
VALIDATION_CODES = frozenset({'opportunity_shape', 'opportunity_decision',
    'opportunity_evidence_shape', 'opportunity_source', 'text_type', 'text_length',
    'text_control', 'text_url', 'text_empty', 'evidence_quote'})
VALIDATION_FIELDS = frozenset({'decision', 'reason', 'evidence', 'source_id', *FIELDS})


class ValidationError(ValueError):
    def __init__(self, diagnostic_code, diagnostic_field=None):
        self.diagnostic_code = (diagnostic_code if isinstance(diagnostic_code, str)
                                and diagnostic_code in VALIDATION_CODES else 'unknown')
        self.diagnostic_field = (diagnostic_field if isinstance(diagnostic_field, str)
                                 and diagnostic_field in VALIDATION_FIELDS else None)
        super().__init__('Invalid opportunity: ' + self.diagnostic_code)


def _check_text(text, limit, key):
    from .digest_content import _URL
    if not isinstance(text, str):
        raise ValidationError('text_type', key)
    if len(text) > limit:
        raise ValidationError('text_length', key)
    # Grounded fields may retain ordinary source layout; reason remains strict.
    if any(unicodedata.category(c).startswith('C') and
           (key == 'reason' or c not in '\t\r\n') for c in text):
        raise ValidationError('text_control', key)
    if _URL.search(text):
        raise ValidationError('text_url', key)
    if key == 'reason' and not text.strip():
        raise ValidationError('text_empty', key)


def _layout(text):
    """Collapse ASCII layout runs and retain each character's source span."""
    chars, spans = [], []
    for match in re.finditer(r'[ \t\r\n]+|[^ \t\r\n]', text):
        token = match.group()
        chars.append(' ' if token[0] in ' \t\r\n' else token)
        spans.append(match.span())
    return ''.join(chars), spans


def _grounded_quote(text, fragments, limit, key):
    # Preserve all previously accepted exact quotes, including partial words.
    if any(text in fragment for fragment in fragments):
        return text
    normalized, _ = _layout(text)
    invalid_match = None
    for fragment in fragments:
        visible, spans = _layout(fragment)
        offset = visible.find(normalized)
        while offset >= 0:
            quote = fragment[spans[offset][0]:spans[offset + len(normalized) - 1][1]]
            try:
                _check_text(quote, limit, key)
            except ValidationError as error:
                invalid_match = error
            else:
                return quote
            offset = visible.find(normalized, offset + 1)
    if invalid_match is not None:
        raise invalid_match
    raise ValidationError('evidence_quote', key)


def _validate_structure(value, texts):
    if not isinstance(value, dict) or set(value) != {'decision', 'reason', 'evidence'}:
        raise ValidationError('opportunity_shape')
    if not isinstance(value['decision'], str) or value['decision'] not in DECISIONS:
        raise ValidationError('opportunity_decision', 'decision')
    reason = value['reason']
    evidence = value['evidence']
    if not isinstance(evidence, dict) or set(evidence) != {'source_id', *FIELDS}:
        raise ValidationError('opportunity_evidence_shape', 'evidence')
    if not isinstance(evidence['source_id'], str) or evidence['source_id'] not in texts:
        raise ValidationError('opportunity_source', 'source_id')
    for key, text, limit in [('reason', reason, 400)] + [
            (key, evidence[key], limit) for key, limit in FIELDS.items()]:
        _check_text(text, limit, key)


REVIEW_NOTICE = 'Источник-кандидат требует проверки: часть сведений не подтверждена цитатами.'
REVIEW_FIELDS = {'company': 'компания', 'position': 'позиция', 'offer': 'предложение',
                 'stages': 'этапы отбора', 'application': 'способ отклика', 'agency': 'условия для агентства'}


def validate(value, texts, *, diagnostics=None, evidence_review=False):
    # Check every invariant before considering optional quote recovery.
    _validate_structure(value, texts)
    canonical = dict(value['evidence'])
    restored, unverified = 0, []
    for key, limit in FIELDS.items():
        text = canonical[key]
        if not text:
            continue
        try:
            canonical[key] = _grounded_quote(text, texts[canonical['source_id']], limit, key)
        except ValidationError as error:
            if not evidence_review or error.diagnostic_code != 'evidence_quote':
                raise
            canonical[key] = ''
            unverified.append(key)
        else:
            restored += canonical[key] != text
    if diagnostics is not None:
        if restored:
            previous = diagnostics.get('whitespace_quotes_restored', 0)
            diagnostics['whitespace_quotes_restored'] = (
                (previous if type(previous) is int and previous >= 0 else 0) + restored)
        if unverified:
            diagnostics['unverified_evidence_fields'] = unverified
            diagnostics['unverified_opportunities'] = 1
    if unverified:
        return {'decision': 'clarify',
                'reason': REVIEW_NOTICE + ' Не подтверждены: ' +
                          ', '.join(REVIEW_FIELDS[key] for key in unverified) + '.',
                'evidence': canonical}
    return {'decision': value['decision'], 'reason': value['reason'], 'evidence': canonical}


def review_item(item):
    """Replace model claims with verified quotes and a local uncertainty notice."""
    evidence = item['opportunity']['evidence']
    item['title'] = evidence['position'] if evidence['position'].strip() else 'Источник требует проверки'
    item['detail'] = (evidence['offer'] + '\n' if evidence['offer'] else '') + REVIEW_NOTICE
    item['priority'] = 0


def _rank(item):
    return {'shortlist': 0, 'clarify': 1, 'reserve': 2}.get(
        item.get('opportunity', {}).get('decision'), 3)


def _facts(item):
    """Assessment fact identity excludes recommendation and source attribution."""
    from .digest_content import _normalize
    assessment = item.get('opportunity')
    if not assessment:
        return None
    return tuple(_normalize(assessment['evidence'][key]) for key in FIELDS)


def _merge_assessment(target, item):
    left, right = target.get('opportunity'), item.get('opportunity')
    if not left or not right:
        return
    if left['decision'] != right['decision']:
        chosen = max((left, right), key=lambda a: {'shortlist': 0, 'clarify': 1, 'reserve': 2}[a['decision']])
        target['opportunity'] = {**chosen, 'reason':
            ('Оценки повторов различаются; требуется уточнение. ' + chosen['reason'])[:400]}


def _needs_review(item):
    """Keep the local review warning attached to its own candidate row."""
    return (REVIEW_NOTICE in item.get('detail', '') or
            REVIEW_NOTICE in item.get('opportunity', {}).get('reason', ''))


def prepare(items, sources):
    from .digest_content import _source_id, _normalize, _item_identity
    catalog = {_source_id(s): s for s in sources}
    counts = {}
    for item in items:
        if item['category'] in ('project', 'vacancy'):
            for ref in set(item['source_ids']):
                counts[ref] = counts.get(ref, 0) + 1

    def broad_key(item):
        evidence = item.get('opportunity', {}).get('evidence', {})
        refs = item['source_ids']
        if (not all(evidence.get(k) for k in ('company', 'position', 'offer')) or
                any(counts.get(ref) != 1 for ref in refs)):
            return None
        # Equality of complete text is required, never fragments or fuzzy titles.
        texts = {_normalize(catalog[ref].get('text') or '') for ref in refs}
        if len(texts) != 1 or not all(texts):
            return None
        return (item['category'], item.get('role', 'other'),
                tuple(sorted(item.get('contacts', []))), tuple(sorted(item.get('risk_signals', []))),
                tuple(_normalize(evidence.get(k, '')) for k in FIELDS), next(iter(texts)))

    output = []
    for item in items:
        refs = list(dict.fromkeys(item['source_ids']))
        if any(ref not in catalog for ref in refs):
            raise ValueError('Неизвестный источник пункта.')
        copy = {**item, 'source_ids': refs}
        if item['category'] not in ('project', 'vacancy') or _needs_review(copy):
            output.append(copy)
            continue
        target = None
        key = broad_key(copy)
        texts = {_normalize(catalog[r].get('text') or '') for r in refs} - {''}
        for existing in output:
            if existing['category'] not in ('project', 'vacancy') or _needs_review(existing):
                continue
            same = (_item_identity(existing) == _item_identity(copy) and
                    _facts(existing) == _facts(copy))
            overlap = set(refs).intersection(existing['source_ids']) or texts.intersection(
                {_normalize(catalog[r].get('text') or '') for r in existing['source_ids']} - {''})
            if (same and overlap) or (key is not None and broad_key(existing) == key):
                target = existing
                break
        if target is None:
            output.append(copy)
        else:
            target['source_ids'] = list(dict.fromkeys(target['source_ids'] + refs))
            target['priority'] = max(target.get('priority', 0), item.get('priority', 0))
            _merge_assessment(target, item)
    ranked = iter(sorted((i for i in output if i['category'] in ('project', 'vacancy')), key=_rank))
    return [next(ranked) if i['category'] in ('project', 'vacancy') else i for i in output]


def lines(item):
    if item['category'] not in ('project', 'vacancy'):
        return []
    assessment = item.get('opportunity')
    if not assessment:
        return ['Этапы отбора: не указано.']
    evidence = assessment['evidence']
    result = ['Рекомендация (оценка модели): ' + DECISIONS[assessment['decision']],
              'Обоснование оценки: ' + assessment['reason']]
    for key, label in (('stages', 'Этапы отбора'), ('application', 'Как податься'),
                       ('agency', 'Условия для агентства')):
        result.append(label + ': ' + (evidence[key] or 'не указано'))
    return result


def summary(items):
    offers = [i for i in items if i['category'] in ('project', 'vacancy')]
    if not offers:
        return []
    counts = '; '.join(f'{label}: {sum(i["category"] == key for i in offers)}'
                       for key, label in (('project', 'проекты'), ('vacancy', 'вакансии')))
    decisions = '; '.join(f'{label.lower()}: {sum(i.get("opportunity", {}).get("decision") == key for i in offers)}'
                          for key, label in DECISIONS.items())
    return ['Извлечённые предложения после объединения повторов: ' + counts + '.',
            'Рекомендации (оценка модели): ' + decisions + '.']


def rows(items, sources):
    from .digest_content import _source_id, _clean, message_link, _ROLES
    catalog = {_source_id(s): s for s in sources}
    result = []
    for item in prepare(items, sources):
        if item['category'] not in ('project', 'vacancy'):
            continue
        assessment = item.get('opportunity', {})
        evidence = assessment.get('evidence', {})
        if assessment:
            if evidence.get('source_id') not in item['source_ids']:
                raise ValueError('Оценка ссылается на другой пункт.')
            validate(assessment, {r: [catalog[r].get('text') or ''] for r in item['source_ids']})
        row = {key: _clean(item.get(key, '')) for key in ('category', 'title', 'detail', 'role')}
        row['role'] = _ROLES.get(item.get('role'), _ROLES['other'])
        row.update({key: _clean(assessment.get(key, 'unknown' if key == 'decision' else '')) for key in ('decision', 'reason')})
        row.update({key: evidence.get(key, '') for key in ('company', 'position', 'stages', 'application', 'agency')})
        row.update({key: [_clean(v) for v in item.get(key, [])] for key in ('contacts', 'risk_signals')})
        row['source_links'] = [{'label': _clean(catalog[ref].get('title') or ref),
                                'url': message_link(catalog[ref]), 'source_id': ref}
                               for ref in item['source_ids']]
        result.append(row)
    return result
