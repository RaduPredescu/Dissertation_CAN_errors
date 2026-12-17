"""Formatter agent (deterministic): validated findings -> versioned page model (JSON) + escaped HTML fragment.

Every string in `page` is PLAIN TEXT (forum-derived content is untrusted): render it as text, never as HTML.
`html` is a ready-made fragment where all text is already escaped and only http(s) links are emitted.
"""
from __future__ import annotations
from datetime import datetime, timezone
from html import escape

from pydantic import BaseModel, Field

from ..common.car import Car
from ..common.i18n import t
from ..common.service import create_app

app = create_app('formatter')
SCHEMA_VERSION = '1.0'


class FormatRequest(BaseModel):
    kind: str = Field(pattern='^(result|needs_input|no_solution)$')
    car: Car
    language: str = Field(default='en', pattern=r'^[a-z]{2}$')
    codes: list[dict] = Field(default_factory=list)
    canfilter_notes: list[str] = Field(default_factory=list)
    items: list[dict] = Field(default_factory=list)
    issues: list[dict] = Field(default_factory=list)
    verdict: str | None = None
    questions: list[dict] = Field(default_factory=list)
    session_id: str | None = None
    workshops: dict | None = None


def _reason(lang: str, reason: str | None) -> str:
    r = (reason or '').lower()
    for key in ('no_results', 'no_forums_configured_for_make'):
        if key in r:
            return t(lang, f'reason_{key}')
    return t(lang, 'reason_other')


def _diagnosis_section(lang: str, it: dict) -> dict:
    title = t(lang, 'symptoms_title') if it['topic_type'] == 'symptoms' else t(lang, 'diagnosis_title', key=it['key'])
    n_agents = len(it.get('agents_consulted', []))
    return {
        'type': 'diagnosis', 'key': it['key'], 'title': title, 'explanation': it['explanation'],
        'confidence': it.get('confidence', 'low'),
        'causes': [{'text': c['cause'], 'likelihood': c.get('likelihood', 'low'), 'source_ids': c['source_ids'],
                    'corroborated_by': len(c.get('corroborated_by', [])), 'found_by': c.get('corroborated_by', [])} for c in it['probable_causes']],
        'solutions': [{'title': s['title'], 'steps': s['steps'], 'source_ids': s['source_ids'],
                       'corroborated_by': len(s.get('corroborated_by', [])), 'found_by': s.get('corroborated_by', []), 'safety_critical': s.get('safety_critical', False),
                       'safety_note': t(lang, 'safety_critical') if s.get('safety_critical') else None} for s in it['solutions']],
        'sources': [{'id': s['id'], 'title': s['title'], 'url': s['url'], 'site': s['site']} for s in it['sources']],
        'agents_consulted': n_agents,
    }


def _workshops_section(lang: str, req: FormatRequest) -> dict | None:
    w = req.workshops
    if not w:
        return None
    status = w.get('status')
    msg = {'no_location': 'workshops_need_location', 'geocode_failed': 'workshops_geocode_failed', 'unavailable': 'workshops_unavailable'}.get(status)
    items = []
    for x in (w.get('workshops') or [])[:20]:
        items.append({'name': str(x.get('name', ''))[:100], 'distance_km': x.get('distance_km'), 'address': x.get('address') or '', 'phone': x.get('phone'),
                      'website': x.get('website'), 'hours': x.get('hours'), 'open_now': x.get('open_now'), 'serves_brand': bool(x.get('serves_brand')),
                      'brand_label': t(lang, 'serves_brand', make=req.car.make) if x.get('serves_brand') else None, 'map_url': x.get('map_url')})
    return {'type': 'workshops', 'title': t(lang, 'workshops_title'), 'status': status, 'location_label': w.get('location_label'),
            'message': t(lang, msg) if msg else (t(lang, 'workshops_none', radius=int(w.get('radius_km') or 15)) if status == 'none_found' else None),
            'items': items, 'note': t(lang, 'workshops_note') if items else None, 'attribution': w.get('attribution'),
            'labels': {'open': t(lang, 'open_now'), 'closed': t(lang, 'closed_now'), 'unknown': t(lang, 'hours_unknown')}}


def build_page(req: FormatRequest) -> dict:
    lang = req.language
    sections: list[dict] = []
    if req.codes:
        sections.append({'type': 'detected_codes', 'title': t(lang, 'codes_title'), 'items': [
            {'code': c['code'], 'description': c.get('description'), 'system': c.get('system'), 'scope': c.get('scope'), 'ecu': (c.get('ecus') or [None])[0],
             'services': c.get('services', []), 'status': c.get('status', []), 'occurrences': c.get('occurrences', 1),
             'evidence': c.get('evidence', [])} for c in req.codes]})
    resolved = [i for i in req.items if i['status'] == 'resolved']
    unresolved = [i for i in req.items if i['status'] != 'resolved']
    sections += [_diagnosis_section(lang, i) for i in resolved]
    if unresolved:
        sections.append({'type': 'unresolved', 'title': t(lang, 'unresolved_title'),
                         'items': [{'key': i['key'], 'reason': _reason(lang, i.get('reason'))} for i in unresolved if i['key'] != 'symptoms']
                         or [{'key': 'symptoms', 'reason': _reason(lang, unresolved[0].get('reason'))}]})
    if req.kind == 'needs_input':
        sections.append({'type': 'questions', 'title': t(lang, 'questions_title'), 'session_id': req.session_id,
                         'submit': {'method': 'POST', 'path': f'/v1/diagnose/{req.session_id}/answers', 'label': t(lang, 'submit')},
                         'questions': req.questions})
    ws = _workshops_section(lang, req)
    if ws:
        sections.append(ws)
    notes = list(req.canfilter_notes) + [i['message'] for i in req.issues if i['severity'] == 'warning']
    if not req.codes:
        notes.insert(0, t(lang, 'no_codes'))
    if req.kind == 'no_solution':
        notes.append(t(lang, 'no_solution'))
    if notes:
        sections.append({'type': 'notes', 'title': t(lang, 'warnings_title'), 'items': notes})
    if req.kind == 'needs_input':
        level, text = 'action_needed', t(lang, 'status_needs_input')
    elif req.kind == 'no_solution':
        level, text = 'warning', t(lang, 'status_no_solution')
    else:
        level = 'ok' if req.verdict == 'pass' and not unresolved else 'warning'
        text = t(lang, 'status_ok')
    return {'title': t(lang, 'title'), 'vehicle': req.car.label(), 'status': {'level': level, 'text': text},
            'summary': {'codes': len(req.codes), 'resolved': len(resolved), 'unresolved': len([i for i in unresolved if i['key'] != 'symptoms' or req.kind != 'needs_input'])},
            'sections': sections, 'disclaimer': t(lang, 'disclaimer'),
            'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'meta': {'validator_verdict': req.verdict, 'language': lang, 'session_id': req.session_id}}


def _safe_href(url: str) -> str | None:
    return escape(url, quote=True) if url.startswith(('https://', 'http://')) else None


def _agents_html(entry: dict) -> str:
    return ''.join(f'<span class="cd-agent">{escape(a.replace("_", "-"))}</span>' for a in entry.get('found_by', []))


def _evidence_html(code: dict) -> str:
    ev = code.get('evidence') or []
    if not ev:
        return ''
    rows = ''.join(f'<li><code>{escape(x["ecu_id"])}</code> <span>{escape(x["service"])}</span> <code>{escape(x["payload_hex"])}</code></li>' for x in ev)
    return f'<details class="cd-evidence"><summary>Frames ({len(ev)})</summary><ul>{rows}</ul></details>'


def render_html(page: dict, lang: str) -> str:
    e = escape
    out = [f'<div class="cd-report cd-{e(page["status"]["level"])}">',
           f'<header class="cd-head"><div><h1>{e(page["title"])}</h1><p class="cd-vehicle">{e(page["vehicle"])}</p></div>',
           f'<p class="cd-status"><span class="cd-dot"></span>{e(page["status"]["text"])}</p></header>']
    for s in page['sections']:
        out.append(f'<section class="cd-{e(s["type"])}"><h2>{e(s["title"])}</h2>')
        if s['type'] == 'detected_codes':
            out.append('<ul class="cd-codelist">' + ''.join(
                f'<li><span class="cd-code">{e(i["code"])}</span>' + (f'<span class="cd-desc">{e(i["description"])}</span>' if i.get('description') else '') + f'<span class="cd-meta">{e(str(i["system"]))} · {e(str(i["scope"]))}</span>'
                f'<span class="cd-ecu">{e(str(i["ecu"]))}</span>' + _evidence_html(i) + '</li>' for i in s['items']) + '</ul>')
        elif s['type'] == 'diagnosis':
            if s['explanation']:
                out.append(f'<p class="cd-explanation">{e(s["explanation"])}</p>')
            if s['causes']:
                out.append(f'<h3>{e(t(lang, "causes"))}</h3><ul>' + ''.join(
                    f'<li><span class="cd-badge cd-l-{e(c["likelihood"])}">{e(c["likelihood"])}</span>{e(c["text"])} '
                    f'{_agents_html(c)}<small class="cd-refs">{e(", ".join(c["source_ids"]))}</small></li>' for c in s['causes']) + '</ul>')
            out.append(f'<h3>{e(t(lang, "solutions"))}</h3><ol>')
            for sol in s['solutions']:
                steps = ''.join(f'<li>{e(x)}</li>' for x in sol['steps'])
                warn = f'<p class="cd-safety">{e(sol["safety_note"])}</p>' if sol['safety_note'] else ''
                conf = f' <small class="cd-badge cd-agree">{e(t(lang, "confirmed_by", n=sol["corroborated_by"]))}</small>' if sol['corroborated_by'] > 1 else ''
                out.append(f'<li><strong>{e(sol["title"])}</strong>{conf}{_agents_html(sol)}{warn}' + (f'<ul>{steps}</ul>' if steps else '')
                           + f' <small class="cd-refs">{e(", ".join(sol["source_ids"]))}</small></li>')
            out.append(f'</ol><h3>{e(t(lang, "sources_title"))}</h3><ul class="cd-sources">')
            for src in s['sources']:
                href = _safe_href(src['url'])
                label = e(f'{src["id"]}: {src["title"] or src["url"]} ({src["site"]})')
                out.append(f'<li><a href="{href}" rel="noopener noreferrer nofollow" target="_blank">{label}</a></li>' if href else f'<li>{label}</li>')
            out.append('</ul>')
        elif s['type'] == 'unresolved':
            out.append('<ul class="cd-unres">' + ''.join(f'<li><span class="cd-code">{e(i["key"])}</span>{e(i["reason"])}</li>' for i in s['items']) + '</ul>')
        elif s['type'] == 'questions':
            out.append(f'<form class="cd-questions" method="post" action="{e(s["submit"]["path"], quote=True)}">')
            for q in s['questions']:
                qid = e(q['id'], quote=True)
                if q.get('type') == 'choice' and q.get('options'):
                    field = f'<select name="{qid}">' + ''.join(f'<option>{e(o)}</option>' for o in q['options']) + '</select>'
                elif q.get('type') == 'yes_no':
                    field = f'<select name="{qid}"><option>yes</option><option>no</option></select>'
                else:
                    field = f'<input type="text" name="{qid}" maxlength="500">'
                out.append(f'<label>{e(q["text"])} {field}</label>')
            out.append(f'<button type="submit">{e(s["submit"]["label"])}</button></form>')
        elif s['type'] == 'workshops':
            if s.get('location_label'):
                out.append(f'<p class="cd-wsloc">{e(s["location_label"])}</p>')
            if s.get('message'):
                out.append(f'<p class="cd-wsmsg">{e(s["message"])}</p>')
            lb = s['labels']
            out.append('<ul class="cd-wslist">')
            for w in s['items']:
                state = ('open', lb['open']) if w['open_now'] is True else ('closed', lb['closed']) if w['open_now'] is False else ('unknown', lb['unknown'])
                href = _safe_href(w['website']) if w.get('website') else None
                maphref = _safe_href(w['map_url']) if w.get('map_url') else None
                links = (f' <a href="{href}" rel="noopener noreferrer nofollow" target="_blank">website</a>' if href else '') + \
                        (f' <a href="{maphref}" rel="noopener noreferrer nofollow" target="_blank">map</a>' if maphref else '')
                out.append(f'<li><div class="cd-wshead"><strong>{e(w["name"])}</strong><span class="cd-wsdist">{e(str(w["distance_km"]))} km</span>'
                           f'<span class="cd-wsstate cd-ws-{state[0]}">{e(state[1])}</span>'
                           + (f'<span class="cd-agent">{e(w["brand_label"])}</span>' if w.get('brand_label') else '') + '</div>'
                           '<div class="cd-wsmeta">' + e(' · '.join(x for x in (w['address'], w.get('phone'), w.get('hours')) if x)) + f'{links}</div></li>')
            out.append('</ul>')
            if s.get('note'):
                out.append(f'<p class="cd-wsnote">{e(s["note"])}</p>')
        elif s['type'] == 'notes':
            out.append('<ul>' + ''.join(f'<li>{e(n)}</li>' for n in s['items']) + '</ul>')
        out.append('</section>')
    out.append(f'<footer class="cd-disclaimer">{e(page["disclaimer"])}</footer></div>')
    return ''.join(out)


@app.post('/v1/run')
def run(req: FormatRequest):
    page = build_page(req)
    return {'schema_version': SCHEMA_VERSION, 'kind': req.kind, 'page': page, 'html': render_html(page, req.language)}
