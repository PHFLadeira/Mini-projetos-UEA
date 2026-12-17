#!/usr/bin/env python3
"""
build_horarios.py — lê os PDFs de horário acadêmico da UEA (planilhas exportadas do
Lyceum) e gera public/pdfs/disciplines.json, o arquivo que o site carrega.

Uso:
    python tools/build_horarios.py                       # semestre mais recente em horarios-fontes/
    python tools/build_horarios.py horarios-fontes/2027_1
    python tools/build_horarios.py horarios-fontes/2027_1 --relatorio relatorio.md

Cada pasta de semestre tem os PDFs (ou planilhas .xlsx) e um cursos.json (veja horarios-fontes/2027_1).
Para incluir um curso novo: copie o arquivo para a pasta e acrescente uma linha em cursos.json.

Modelo de dados: UMA LINHA POR TURMA.
  code   chave única da turma  ("ESTBAS001~EEL", "ESTEEL0714~EEL~2")
  sigla  código real da disciplina ("ESTBAS001") — é ele que casa com a grade curricular
Disciplinas com a mesma sigla em cursos diferentes (ou em turmas diferentes do mesmo
curso) viram linhas separadas, cada uma com seu próprio horário.

Requer: pip install pdfplumber openpyxl   (openpyxl só é usado para arquivos .xlsx)
"""
import argparse
import datetime
import json
import re
import sys
import unicodedata
from pathlib import Path

import pdfplumber

ROOT = Path(__file__).resolve().parent.parent
DAYS = ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb']

PERIOD_RX = r'(\d+)\s*[º°o]\s*PER[ÍI]ODO'
OPT_RX = r'DISCIPLINAS?\s+OPTATIVAS?|\bOPTATIVAS?\b'
FORA_RX = r'FORA\s+D[EO]\s+PER[ÍI]ODO'
SIGLA_RX = re.compile(r'[A-Z]{2,}[A-Z0-9]*\d{2,}')
DAY_RX = re.compile(r'^([2-6])\s*[ªa°º]?$')
TIME_RX = re.compile(r'(\d{1,2}:\d{2})(\d{1,2}:\d{2})')
CTX_KEYS = ('turno', 'curriculo', 'grade', 'turma')


# ───────────────────────── utilidades de texto ─────────────────────────

def strip_acc(s):
    return ''.join(c for c in unicodedata.normalize('NFD', s or '') if unicodedata.category(c) != 'Mn')


def clean(s):
    return re.sub(r'\s+', ' ', (s or '')).strip()


def up(s):
    return strip_acc(clean(s)).upper()


def to_int(s, default=0):
    m = re.search(r'\d+', s or '')
    return int(m.group(0)) if m else default


def parse_ct(s):
    """Créditos (CT). Na planilha da Computação, "4.4.0" (total.teórico.prático) foi convertido
    pelo Excel em data (nº de série 36620 = 04/04/2000): o dia é o total de créditos.
    "2.1" (teórico.prático) vale 3 créditos."""
    s = clean(s)
    if re.fullmatch(r'3[6-9]\d{3}', s):
        return (datetime.date(1899, 12, 30) + datetime.timedelta(days=int(s))).day
    m = re.fullmatch(r'(\d+)\.(\d+)', s)
    if m:
        return int(m.group(1)) + int(m.group(2))
    return to_int(s)


def pad_time(t):
    h, m = t.split(':')
    return f'{int(h):02d}:{m}'


def parse_times(raw):
    """'07:30\\n09:10' -> [('07:30','09:10')]. Devolve (lista, texto_não_reconhecido)."""
    flat = re.sub(r'\s+', '', raw or '')
    if not flat:
        return [], ''
    found = [(pad_time(a), pad_time(b)) for a, b in TIME_RX.findall(flat)]
    return found, ('' if found else clean(raw))


def join_multiline(raw, kind):
    """Une células quebradas em várias linhas, sem colar códigos diferentes."""
    parts = [p.strip() for p in (raw or '').split('\n') if p.strip()]
    if not parts:
        return ''
    if kind == 'text':
        return ' '.join(parts)
    # kind == 'prereq': se for só códigos, junta com ' / ' (código completo) ou '' (código partido)
    whole = ' '.join(parts)
    if re.fullmatch(r'[A-Z0-9,/\s]+', whole):
        out = parts[0]
        for p in parts[1:]:
            out += (' / ' if re.search(r'[A-Z]{3,}\d{3,}$', out) else '') + p
        return out
    return whole


def is_title_cell(text):
    t = up(text)
    if re.match(r'^' + PERIOD_RX.replace('PER[ÍI]ODO', 'PERIODO'), t):
        return 'p'
    if re.search(r'DISCIPLINAS?\s+OPTATIVAS?', t):
        return 'o'
    if re.search(r'FORA\s+D[EO]\s+PERIODO', t):
        return 'f'
    return ''


def period_label(kind, text):
    if kind == 'p':
        n = re.search(r'(\d+)', text).group(1)
        return f'{int(n)}º'
    return 'Optativa' if kind == 'o' else 'Fora de Período'


# ───────────────────────── leitura do PDF ─────────────────────────

def inside(m, b):
    return m['x0'] >= b[0] - 2 and m['x1'] <= b[2] + 2 and m['top'] >= b[1] - 2 and m['bottom'] <= b[3] + 2


def read_pdf(path, cfg, avisos):
    rows = []
    period, sec = '?', 0
    rel = None          # deslocamentos das colunas em relação à coluna SIGLA (vale entre tabelas)
    rel_days = None
    hdr_sab = None

    with pdfplumber.open(path) as pdf:
        for pno, page in enumerate(pdf.pages, 1):
            tables = page.find_tables()
            bboxes = [t.bbox for t in tables]

            # títulos de período que ficam FORA das tabelas (ex.: Engenharia Química)
            events = [(t.bbox[1], 'table', t) for t in tables]
            for rx, kind in ((PERIOD_RX, 'p'), (OPT_RX, 'o'), (FORA_RX, 'f')):
                for m in page.search(rx, regex=True, case=False):
                    if any(inside(m, b) for b in bboxes):
                        continue
                    events.append((m['top'], 'title', (kind, m['text'])))
            events.sort(key=lambda e: e[0])

            for _, etype, payload in events:
                if etype == 'title':
                    kind, text = payload
                    period, sec = period_label(kind, text), sec + 1
                    continue

                data = payload.extract()
                row_title = {}
                for rx, kind in ((PERIOD_RX, 'p'), (r'DISCIPLINAS?\s+OPTATIVAS?', 'o'), (FORA_RX, 'f')):
                    for m in page.search(rx, regex=True, case=False):
                        if not inside(m, payload.bbox):
                            continue
                        for ri_, rg in enumerate(payload.rows):
                            if rg.bbox[1] - 2 <= m['top'] <= rg.bbox[3] + 2:
                                row_title[ri_] = (kind, m['text'])
                                break
                sigla_abs = None        # coluna SIGLA desta tabela (quando ela tem cabeçalho)
                n = len(data)
                for ri, r in enumerate(data):
                    cells = [clean(c) for c in r]
                    nonempty = [c for c in cells if c]
                    ups = [up(c) for c in cells]

                    # cabeçalho de colunas
                    if 'SIGLA' in ups and 'DISCIPLINA' in ups:
                        s = ups.index('SIGLA')
                        sigla_abs = s
                        rel = {'disc': ups.index('DISCIPLINA') - s}
                        for i, u in enumerate(ups):
                            if u.startswith('TURMA'): rel['turma'] = i - s
                            elif u.startswith('TURNO'): rel['turno'] = i - s
                            elif u.startswith('CURR'): rel['curriculo'] = i - s
                            elif u.startswith('GRADE'): rel['grade'] = i - s
                            elif u == 'CT': rel['ct'] = i - s
                            elif u.startswith('CH'): rel['ch'] = i - s
                            elif 'REQUISITO' in u: rel['prereq'] = i - s
                            elif u.startswith('VAGA'): rel['vagas'] = i - s
                            elif u == 'SALA': rel['sala'] = i - s
                            elif 'LYCEUM' in u: rel['lyceum'] = i - s
                            elif u in ('PROFESSOR', 'NOME') and 'prof' not in rel: rel['prof'] = i - s
                        if 'sala' not in rel and 'vagas' in rel:      # cabeçalho SALA em branco em alguns blocos
                            rel['sala'] = rel['vagas'] + 1
                        rel_days = None
                        hdr_sab = next((i - s for i, u in enumerate(ups) if u.startswith('SAB')), None)
                        continue
                    # linha de dias "(NOME) | 2ª 3ª 4ª 5ª 6ª SAB" logo abaixo do cabeçalho
                    if sum(1 for c in cells if DAY_RX.match(c)) >= 3 and sigla_abs is not None and rel is not None:
                        s = sigla_abs
                        if 'NOME' in ups:
                            rel['prof'] = ups.index('NOME') - s
                        for i, u in enumerate(ups):
                            if 'LYCEUM' in u and 'lyceum' not in rel:
                                rel['lyceum'] = i - s
                        if 'lyceum' not in rel and 'sala' not in rel and 'prof' in rel:     # 'Nº Lyceum' quebrado em duas linhas
                            rel['lyceum'] = rel['prof'] - 1
                        rel_days = {}
                        for i, c in enumerate(cells):
                            m = DAY_RX.match(c)
                            if m:
                                rel_days[DAYS[int(m.group(1)) - 2]] = i - s
                            elif up(c).startswith('SAB'):
                                rel_days['Sáb'] = i - s
                        if 'Sáb' not in rel_days and hdr_sab is not None:
                            rel_days['Sáb'] = hdr_sab
                        continue

                    # títulos dentro da tabela
                    first = nonempty[0] if nonempty else ''
                    kind = is_title_cell(first) if len(nonempty) <= 2 else ''
                    if not kind and ri in row_title and len(nonempty) <= 2:
                        kind, first = row_title[ri]
                    if not kind and len(nonempty) == 1 and up(first) in ('OPTATIVA', 'OPTATIVAS'):
                        nxt = [up(c) for c in (data[ri + 1] if ri + 1 < n else [])]
                        if 'CURSO' in nxt or 'SIGLA' in nxt:
                            kind = 'o'
                    if kind:
                        period, sec = period_label(kind, first), sec + 1
                        continue
                    if len(nonempty) <= 1:
                        continue          # linha em branco / título geral do PDF

                    if rel is None:
                        continue

                    # localizar a coluna SIGLA desta linha
                    if sigla_abs is not None:
                        s = sigla_abs
                    else:
                        s = next((i for i in range(min(8, len(cells))) if SIGLA_RX.fullmatch(cells[i])), None)
                        if s is None:
                            avisos.append(f'p.{pno}: linha sem sigla reconhecida ignorada: {nonempty[:4]}')
                            continue

                    def raw(k):
                        i = s + rel[k] if k in rel else -999
                        return r[i] if 0 <= i < len(r) and r[i] else ''

                    def txt(k):
                        return clean(raw(k))

                    disc = join_multiline(raw('disc'), 'text')
                    if not disc or up(disc) in ('OPTATIVA', 'OPTATIVAS'):
                        continue

                    # horários
                    schedule, bad = [], []
                    days = rel_days or {d: rel['prof'] + 1 + i for i, d in enumerate(DAYS)}
                    for d in DAYS:
                        if d not in days:
                            continue
                        i = s + days[d]
                        cell = r[i] if 0 <= i < len(r) and r[i] else ''
                        times, unknown = parse_times(cell)
                        for a, b in times:
                            schedule.append({'day': d, 'start': a, 'end': b})
                        if unknown:
                            bad.append(f'{d}: "{unknown}"')

                    sigla_raw = join_multiline(r[s], 'text') if s < len(r) and r[s] else ''
                    obs = []
                    mnote = re.search(r'\(([^)]*)\)', sigla_raw)
                    if mnote:
                        obs.append(mnote.group(1))
                        sigla_raw = re.sub(r'[/\s]*\([^)]*\)', '', sigla_raw)
                    sigla = sigla_raw.strip(' /')
                    extra = re.fullmatch(r'([A-Z]{3,}\d{3,})\s+([^\d]+)', sigla)
                    if extra:                       # anotação junto da sigla (ex.: 'ESTCMP070 VISÃO + DEEEP')
                        sigla = extra.group(1)
                        obs.append(clean(extra.group(2)))
                    if sigla in ('-', '—'):
                        sigla = ''

                    turno_raw = txt('turno')
                    reserva = turno_raw.upper().startswith('RESERVA')
                    row = {
                        'sigla': sigla, 'disciplina': disc,
                        'ct_raw': txt('ct'), 'ch_raw': txt('ch'),
                        'prereq': join_multiline(raw('prereq'), 'prereq'),
                        'vagas_raw': txt('vagas'), 'sala': txt('sala'),
                        'professor': join_multiline(raw('prof'), 'text'),
                        'lyceum': txt('lyceum'),
                        'schedule': schedule, 'periodo': period, 'pag': pno,
                        'reserva': reserva, 'obs': obs,
                        '_sec': sec, '_ctx': {}, '_bad': bad,
                    }
                    for k in CTX_KEYS:
                        v = txt(k)
                        if k == 'turno' and reserva:
                            v = ''
                        row['_ctx'][k] = v
                    if reserva:
                        row['turma_propria'] = txt('turma')
                        row['_ctx']['turma'] = ''
                    rows.append(row)
    return rows


def read_xlsx(path, cfg, avisos):
    """Planilha .xlsx exportada do Lyceum: mesmo layout do PDF, mas lida célula a célula."""
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)      # fórmulas (ex.: =$N$11) viram o valor
    ws = next((w for w in wb.worksheets if any(
        up(str(c.value)) in ('SIGLA', 'CODIGO') for row in w.iter_rows(max_row=30) for c in row if c.value)), wb.worksheets[0])

    # células mescladas na vertical (turno, currículo, grade, turma...) repetem o valor em todas as linhas
    merged = {}
    for rng in ws.merged_cells.ranges:
        if rng.min_col == rng.max_col and rng.max_row > rng.min_row:
            v = ws.cell(rng.min_row, rng.min_col).value
            for r in range(rng.min_row, rng.max_row + 1):
                merged[(r, rng.min_col)] = v

    def val(r, c, fill=True):
        v = merged.get((r, c), ws.cell(r, c).value) if fill else ws.cell(r, c).value
        if v is None:
            return ''
        if isinstance(v, float) and v == int(v):
            v = int(v)
        return clean(str(v))

    rows = []
    period, sec = '?', 0
    cols = None         # nome -> nº da coluna (do último cabeçalho)
    daycols = {}
    for r in range(1, ws.max_row + 1):
        first = val(r, 1, False)
        kind = is_title_cell(first) if first and not val(r, 6, False) else ''
        if kind:
            period, sec = period_label(kind, first), sec + 1
            continue
        labels = {c: up(val(r, c, False)) for c in range(1, ws.max_column + 1) if val(r, c, False)}
        if ('SIGLA' in labels.values() or 'CODIGO' in labels.values()) and 'DISCIPLINA' in labels.values():
            cols = {}
            for c, u in labels.items():
                if u.startswith('TURMA'): cols['turma'] = c
                elif u.startswith('TURNO'): cols['turno'] = c
                elif u.startswith('CURR'): cols['curriculo'] = c
                elif u.startswith('GRADE'): cols['grade'] = c
                elif u in ('SIGLA', 'CODIGO'): cols['sigla'] = c
                elif u == 'DISCIPLINA': cols['disc'] = c
                elif u == 'CT': cols['ct'] = c
                elif u.startswith('CH'): cols['ch'] = c
                elif 'REQUISITO' in u: cols['prereq'] = c
                elif u.startswith('VAGA'): cols['vagas'] = c
                elif u == 'SALA': cols['sala'] = c
                elif 'LYCEUM' in u: cols['lyceum'] = c
            continue
        if cols is not None and ('NOME' in labels.values() or sum(1 for u in labels.values() if DAY_RX.match(u)) >= 3):
            daycols = {}
            for c, u in labels.items():
                m = DAY_RX.match(u)
                if m: daycols[DAYS[int(m.group(1)) - 2]] = c
                elif u.startswith('SAB'): daycols['Sáb'] = c
                elif u in ('NOME', 'OBSERVACAO'): cols['prof'] = c
                elif 'LYCEUM' in u: cols['lyceum'] = c
            if 'prof' not in cols and 'lyceum' in cols:      # sub-cabeçalho sem 'NOME' (optativas)
                cols['prof'] = cols['lyceum'] + 1
            continue
        if cols is None or not val(r, cols['disc']):
            continue
        sig = val(r, cols['sigla'])
        sem_sigla = not sig and any(parse_times(val(r, c, False))[0] for c in daycols.values())    # disciplina sem código
        if not (SIGLA_RX.fullmatch(sig) or sem_sigla):
            continue

        schedule, bad = [], []
        for d in DAYS:
            if d in daycols:
                cell = str(ws.cell(r, daycols[d]).value or '')
                if ';' in cell:          # digitação: '09;10' no lugar de '09:10'
                    avisos.append(f'{cfg["curso"]} {val(r, cols["sigla"])}: horário "{clean(cell)}" com ";" no lugar de ":" — interpretado como {clean(cell.replace(";", ":"))}')
                    cell = cell.replace(';', ':')
                times, unknown = parse_times(cell)
                for a, b in times:
                    schedule.append({'day': d, 'start': a, 'end': b})
                if unknown:
                    bad.append(f'{d}: "{unknown}"')
        prereq = val(r, cols['prereq']) if 'prereq' in cols else ''
        disc, obs = val(r, cols['disc']), []
        mres = re.search(r'\(([^)]*RESERVA[^)]*)\)', disc, re.I)
        if mres:
            obs.append(clean(mres.group(1)).capitalize())
            disc = clean(disc.replace(mres.group(0), ''))
        rows.append({
            'sigla': val(r, cols['sigla']), 'disciplina': disc,
            'ct_raw': val(r, cols['ct']), 'ch_raw': val(r, cols['ch']),
            'prereq': prereq, 'vagas_raw': val(r, cols['vagas']), 'sala': val(r, cols['sala']),
            'professor': val(r, cols['prof']), 'lyceum': val(r, cols['lyceum']),
            'schedule': schedule, 'periodo': period, 'pag': 1,
            'reserva': False, 'obs': obs, '_sec': sec, '_bad': bad,
            '_ctx': {k: val(r, cols[k]) for k in CTX_KEYS},
        })
    return rows


# ───────────────────────── pós-processamento ─────────────────────────

def fill_turma(grp):
    """O rótulo da turma fica numa célula mesclada e centralizada, então pode aparecer no meio do
    bloco. Um bloco novo (outra turma) começa quando uma sigla se repete."""
    blocks, cur, seen = [], [], set()
    for r in grp:
        key = r['sigla'] or r['disciplina']
        if key in seen:
            blocks.append(cur)
            cur, seen = [], set()
        cur.append(r)
        seen.add(key)
    blocks.append(cur)

    labels = [next((r['_ctx']['turma'] for r in b if r['_ctx']['turma']), '') for b in blocks]
    if not labels[0]:       # 1º bloco sem rótulo: deriva do primeiro rótulo seguinte (T02 -> T01)
        nxt = next((l for l in labels if l), '')
        labels[0] = re.sub(r'_T0[2-9]$', '_T01', nxt)
    for i in range(1, len(labels)):
        labels[i] = labels[i] or labels[i - 1]
    for b, lab in zip(blocks, labels):
        for r in b:
            r['turma'] = r['_ctx']['turma'] or lab


def fill_context(rows):
    """Células mescladas só trazem o valor numa linha do bloco: propaga dentro de cada seção."""
    by_sec = {}
    for r in rows:
        by_sec.setdefault(r['_sec'], []).append(r)
    for grp in by_sec.values():
        for k in CTX_KEYS:
            if k == 'turma':
                continue
            vals = [r['_ctx'][k] for r in grp]
            last = ''
            for r in grp:
                last = r['_ctx'][k] or last
                r[k] = last
            first = next((v for v in vals if v), '')
            for r in grp:
                if r[k] == '':
                    r[k] = first
                else:
                    break
        fill_turma(grp)
    for r in rows:
        if r.get('turma_propria'):
            r['turma'] = r['turma_propria']


def slug(s):
    return re.sub(r'[^A-Z0-9]+', '-', up(s)).strip('-')[:40]


def build_entries(rows, cfg, avisos):
    notas = cfg.get('notas', {})
    curso, chave = cfg['curso'], cfg['chave']
    seen = {}            # (sigla|slug) -> nº de turmas já vistas
    first_name = {}
    first_turma = {}
    entries = []

    for r in rows:
        sigla = r['sigla']
        base = sigla or slug(r['disciplina'])
        ct, ch = parse_ct(r['ct_raw']), to_int(r['ch_raw'])
        if ct > ch and ct >= 10 and 0 < ch <= 8:
            avisos.append(f'{curso} {sigla}: CT e CH estavam trocados no PDF (CT {ct}/CH {ch}) — corrigido para CT {ch}/CH {ct}')
            ct, ch = ch, ct

        n = seen.get(base, 0) + 1
        seen[base] = n
        key = f'{base}~{chave}' + (f'~{n}' if n > 1 else '')
        name = r['disciplina']
        if n == 1:
            first_name[base], first_turma[base] = name, r['turma']
        elif up(name) == up(first_name[base]):
            suffix = r['turma'] if r['turma'] and r['turma'] != first_turma[base] else f'turma {n}'
            name = f'{name} ({suffix})'

        prereq = re.sub(r'\b([A-Z]{3,})\s+(\d{3})\b', r'\1\2', r['prereq'])    # 'ESTEMA 701' -> 'ESTEMA701'
        prereq = re.sub(r'(Pr[ée])- ', r'\1-', prereq)          # hífen de quebra de linha
        if set(prereq) <= set('*') or prereq in ('-', '_'):
            if prereq.startswith('*'):
                avisos.append(f'{curso} {sigla}: pré-requisito veio como "{prereq}" no PDF — deixado em branco')
            prereq = ''
        room = r['sala']
        if not room or room in ('-',) or up(room) == 'SEM SALA':
            room = '?'
        elif re.fullmatch(r'[A-Za-z]*\d+\s+(?:[Ee]\s+)?[A-Za-z]+\d+', room):
            room = re.sub(r'\s+(?:[Ee]\s+)?', ' e ', room)    # duas salas: 'A1 E A6' / 'D3 A28' -> 'A1 e A6'
        else:
            room = room.replace(' ', '')
        vagas = int(r['vagas_raw']) if re.fullmatch(r'\d+', r['vagas_raw'] or '') else 0
        if r['vagas_raw'] and not re.fullmatch(r'\d+', r['vagas_raw']) and not r['vagas_raw'] in ('-',):
            avisos.append(f'{curso} {sigla}: vagas "{r["vagas_raw"]}" não é número — usado 0')
        if not sigla:
            avisos.append(f'{curso}: "{name}" veio sem sigla na fonte')
        for b in r['_bad']:
            avisos.append(f'{curso} {sigla}: horário não reconhecido ({b}) — ignorado')

        obs = list(r['obs'])
        if r['reserva']:
            obs.append(f'Reserva de vaga na turma {r["turma"]}')
        if sigla in notas:
            obs.append(notas[sigla])
        if not r['schedule']:
            avisos.append(f'{curso} {sigla or name}: sem horário no PDF')

        period = r['periodo']
        entries.append({
            'code': key,
            'sigla': sigla,
            'name': name,
            'course': curso,
            'courses': [curso],
            'period': period,
            'turma': r['turma'],
            'curriculo': r['curriculo'],
            'grade': r['grade'],
            'ct': ct, 'ch': ch, 'vagas': vagas, 'room': room,
            'prereq': prereq,
            'professor': r['professor'],
            'lyceum': re.sub(r'^LYCEUM\s+', '', r['lyceum']),      # cabeçalho quebrado junto do nº
            'schedule': r['schedule'],
            'obs': '; '.join(obs),
            'reserva': r['reserva'],
            # compatibilidade com a aba Consulta (visão por curso)
            'namesByCourse': {curso: name},
            'periodsByCourse': {curso: period},
            'schedulesByCourse': {curso: r['schedule']},
        })
    return entries


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('pasta', nargs='?', help='pasta do semestre (padrão: a mais recente em horarios-fontes/)')
    ap.add_argument('--saida', default=str(ROOT / 'public' / 'pdfs' / 'disciplines.json'))
    ap.add_argument('--relatorio', help='grava um relatório .md com avisos e contagens')
    args = ap.parse_args()

    base = ROOT / 'horarios-fontes'
    pasta = Path(args.pasta) if args.pasta else sorted(p for p in base.iterdir() if p.is_dir())[-1]
    pasta = pasta if pasta.is_absolute() else (Path.cwd() / pasta)
    conf = json.loads((pasta / 'cursos.json').read_text(encoding='utf-8'))

    todas, avisos, resumo = [], [], []
    for cfg in conf['cursos']:
        pdf = pasta / cfg['arquivo']
        av = []
        rows = read_xlsx(pdf, cfg, av) if pdf.suffix.lower() == '.xlsx' else read_pdf(pdf, cfg, av)
        for r in rows:       # correções de erros de digitação da fonte, declaradas em cursos.json
            novo = cfg.get('correcao_siglas', {}).get(f"{r['sigla']}|{r['disciplina']}")
            if novo:
                av.append(f"{cfg['curso']} {r['sigla']} ({r['disciplina']}): sigla corrigida para {novo} (erro de digitação na fonte)")
                r['sigla'] = novo
            t = r['_ctx'].get('turma', '')
            if t in cfg.get('correcao_turmas', {}):
                av.append(f"{cfg['curso']} {r['sigla']}: turma \"{t}\" corrigida para \"{cfg['correcao_turmas'][t]}\" (erro de digitação na fonte)")
                r['_ctx']['turma'] = cfg['correcao_turmas'][t]
        fill_context(rows)
        ents = build_entries(rows, cfg, av)
        for e in ents:       # campos que o PDF não entrega (célula mesclada/deslocada), declarados em cursos.json
            fix = cfg.get('correcao_campos', {}).get(e['sigla'])
            if fix:
                e.update(fix)
                av.append(f"{cfg['curso']} {e['sigla']}: preenchido manualmente conforme o PDF — " + ', '.join(f'{k}={v}' for k, v in fix.items()))
        todas += ents
        avisos += av
        per = {}
        for e in ents:
            per[e['period']] = per.get(e['period'], 0) + 1
        resumo.append((cfg['curso'], len(ents), per))

    avisos = list(dict.fromkeys(avisos))
    keys = [e['code'] for e in todas]
    assert len(keys) == len(set(keys)), 'chaves duplicadas: ' + str({k for k in keys if keys.count(k) > 1})

    Path(args.saida).write_text(json.dumps(todas, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')

    lines = [f'# Horários {conf["semestre"]} — {len(todas)} turmas\n']
    for curso, n, per in resumo:
        lines.append(f'- **{curso}**: {n} turmas — ' + ', '.join(f'{k}: {v}' for k, v in per.items()))
    lines.append(f'\n## Avisos ({len(avisos)})\n')
    lines += [f'- {a}' for a in avisos] or ['- nenhum']
    rel = '\n'.join(lines) + '\n'
    if args.relatorio:
        Path(args.relatorio).write_text(rel, encoding='utf-8')
    sys.stdout.buffer.write(rel.encode('utf-8', 'replace'))
    print(f'\n-> {args.saida}', file=sys.stderr)


if __name__ == '__main__':
    main()
