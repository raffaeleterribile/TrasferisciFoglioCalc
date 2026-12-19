#!/usr/bin/env python3
"""Trasferisce un foglio ODS e le definizioni di stile dal backup.

Nessuna dipendenza esterna (solo libreria standard Python)
Uso: python trasferisci_foglio_calc.py backup.ods corrente.ods recuperato.ods --origine Foglio1 --destinazione FoglioVuoto
"""
import argparse
import copy
import re
import os
import tempfile
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET

BASE = 'urn:oasis:names:tc:opendocument:xmlns:'
NS = {k: BASE + k + ':1.0' for k in ('office', 'table', 'style', 'text')}
# I prefissi ODF non corrispondono sempre al nome dell'URI.
NS.update({
    'draw': BASE + 'drawing:1.0',
    'svg': BASE + 'svg-compatible:1.0',
    'number': BASE + 'datastyle:1.0',
})
Q = lambda prefix, local: '{%s}%s' % (NS[prefix], local)
for _prefix, _uri in NS.items():
    ET.register_namespace(_prefix, _uri)
STYLE_CONTAINERS = ('font-face-decls', 'styles', 'automatic-styles', 'master-styles')
# Riferimenti a nomi di stile/font/formato, non a nomi di celle o fogli.
REF_NAMES = {
    'style-name', 'default-cell-style-name', 'parent-style-name',
    'next-style-name', 'data-style-name', 'percentage-data-style-name',
    'list-style-name', 'master-page-name', 'page-layout-name',
    'font-name', 'font-name-asian', 'font-name-complex',
    'apply-style-name', 'text-style-name', 'default-style-name',
    'citation-style-name', 'citation-body-style-name',
    'class-names', 'font-name-western',
}
REF_NS = {NS['style'], NS['table'], NS['text'], NS['draw']}


def parse(data):
    return ET.fromstring(data)


def read_xml(z, name):
    return parse(z.read(name))


def find_sheet(root, name):
    sheets = root.findall('./' + Q('office','body') + '/' + Q('office','spreadsheet') + '/' + Q('table','table'))
    matches = [x for x in sheets if x.get(Q('table', 'name')) == name]
    if len(matches) != 1:
        available = ', '.join(repr(x.get(Q('table', 'name'))) for x in sheets)
        raise ValueError(f"Foglio {name!r} non trovato univocamente. Disponibili: {available}")
    return matches[0]


def style_sections(root):
    return {local: root.find(Q('office', local)) for local in STYLE_CONTAINERS}


def definition_name(element):
    return element.get(Q('style', 'name'))


def collect_defs(root):
    for section_name, section in style_sections(root).items():
        if section is not None:
            for item in section:
                name = definition_name(item)
                if name:
                    yield section_name, item, name


def ref_attr(attr):
    if not attr.startswith('{'):
        return False
    namespace, local = attr[1:].split('}', 1)
    return namespace in REF_NS and local in REF_NAMES


def rename_references(element, mapping):
    for node in element.iter():
        for attr, value in list(node.attrib.items()):
            if not ref_attr(attr):
                continue
            if attr.endswith('}class-names'):
                # draw:class-names contiene una lista di stili separati da spazi.
                node.set(attr, ' '.join(mapping.get(name, name) for name in value.split()))
            elif value in mapping:
                node.set(attr, mapping[value])



def namespace_declarations(data):
    """Rileva anche prefissi usati solo nei VALORI degli attributi (es. of:=...)."""
    result = {}
    for _, pair in ET.iterparse(__import__('io').BytesIO(data), events=('start-ns',)):
        prefix, uri = pair
        if prefix in result and result[prefix] != uri:
            raise ValueError(f'Prefisso XML ridefinito: {prefix}')
        result[prefix] = uri
    return result


def serialize_with_namespaces(root, declarations):
    data = ET.tostring(root, encoding='UTF-8', xml_declaration=True)
    match = re.search(rb'<[^!?][^>]*>', data)
    if not match:
        raise ValueError('Radice XML non trovata')
    opening = match.group(0)
    extra = []
    for prefix, uri in declarations.items():
        if not prefix:  # il namespace di default non e' usato nelle formule
            continue
        key = ('xmlns:' + prefix).encode('ascii')
        found = re.search(rb'\s' + re.escape(key) + rb'=[\"\']([^\"\']+)[\"\']', opening)
        if found:
            if found.group(1).decode('utf-8') != uri:
                raise ValueError(f'Namespace in conflitto: {prefix}')
            continue
        from xml.sax.saxutils import quoteattr
        extra.append((' ' + 'xmlns:' + prefix + '=' + quoteattr(uri)).encode('utf-8'))
    return data[:match.end()-1] + b''.join(extra) + data[match.end()-1:]

def transfer(source, target, src_name, dst_name):
    source_ns = namespace_declarations(source.read('content.xml'))
    target_ns = namespace_declarations(target.read('content.xml'))
    for prefix, uri in source_ns.items():
        if prefix in target_ns and target_ns[prefix] != uri:
            raise ValueError(f'Namespace incompatibile tra i documenti: {prefix}')
    target_ns.update(source_ns)
    target_ns['of'] = 'urn:oasis:names:tc:opendocument:xmlns:of:1.2'
    sc = read_xml(source, 'content.xml')
    tc = read_xml(target, 'content.xml')
    ss = read_xml(source, 'styles.xml')
    ts = read_xml(target, 'styles.xml')
    old_sheet = find_sheet(sc, src_name)
    try:
        target_sheet = find_sheet(tc, dst_name)
    except ValueError:
        # Il foglio non esiste: verrà aggiunto con il nome richiesto.
        target_sheet = None

    # Importa le definizioni con nomi nuovi per non alterare gli altri fogli.
    # Importiamo tutte le definizioni nominate: include dipendenze indirette
    # (es. stili di cella -> formati numerici -> font).
    source_defs = [('content.xml', section, node, name)
                   for section, node, name in collect_defs(sc)]
    source_defs += [('styles.xml', section, node, name)
                    for section, node, name in collect_defs(ss)]
    existing = {name for root in (tc, ts) for _, _, name in collect_defs(root)}
    existing.update(name for _, _, _, name in source_defs)
    mapping = {}
    for _, _, _, name in source_defs:
        if name in mapping:
            continue
        base = 'RECUP_' + name
        candidate = base
        index = 2
        while candidate in existing:
            candidate = f'{base}_{index}'
            index += 1
        mapping[name] = candidate
        existing.add(candidate)

    roots = {'content.xml': tc, 'styles.xml': ts}
    for file_name, section_name, node, name in source_defs:
        root = roots[file_name]
        section = root.find(Q('office', section_name))
        if section is None:
            section = ET.Element(Q('office', section_name))
            # Mantiene l'ordine usuale delle sezioni ODF.
            ordering = {'font-face-decls': 0, 'styles': 1,
                        'automatic-styles': 2, 'master-styles': 3}
            before = None
            for child in root:
                local = child.tag.split('}', 1)[-1]
                if local in ordering and ordering[local] > ordering[section_name]:
                    before = child
                    break
            if before is not None:
                root.insert(list(root).index(before), section)
            else:
                body = root.find(Q('office', 'body'))
                if body is not None:
                    root.insert(list(root).index(body), section)
                else:
                    root.append(section)
        cloned = copy.deepcopy(node)
        cloned.set(Q('style', 'name'), mapping[name])
        rename_references(cloned, mapping)
        section.append(cloned)

    replacement = copy.deepcopy(old_sheet)
    replacement.set(Q('table', 'name'), dst_name)
    rename_references(replacement, mapping)
    parent = tc.find('./' + Q('office','body') + '/' + Q('office','spreadsheet'))
    if target_sheet is None:
        parent.append(replacement)
    else:
        parent.insert(list(parent).index(target_sheet), replacement)
        parent.remove(target_sheet)

    # Verifica almeno la struttura XML e il foglio sostituito.
    result_content = serialize_with_namespaces(tc, target_ns)
    result_styles = serialize_with_namespaces(ts, namespace_declarations(target.read('styles.xml')) | namespace_declarations(source.read('styles.xml')))
    find_sheet(parse(result_content), dst_name)
    parse(result_styles)
    return {'content.xml': result_content, 'styles.xml': result_styles}, len(source_defs)


def write_package(target, output, changes):
    mimetype = b'application/vnd.oasis.opendocument.spreadsheet'
    with zipfile.ZipFile(target, 'r') as src, zipfile.ZipFile(output, 'w') as dst:
        # mimetype deve essere il primo elemento e non compresso.
        mime_info = zipfile.ZipInfo('mimetype')
        mime_info.compress_type = zipfile.ZIP_STORED
        dst.writestr(mime_info, src.read('mimetype'))
        for info in src.infolist():
            if info.filename == 'mimetype':
                continue
            dst.writestr(info, changes.get(info.filename, src.read(info.filename)))
    with zipfile.ZipFile(output) as check:
        bad = check.testzip()
        if bad:
            raise ValueError(f'Archivio ZIP non valido: {bad}')
        if check.namelist()[0] != 'mimetype' or check.read('mimetype') != mimetype:
            raise ValueError('Mimetype ODS non valido')
        for name in ('content.xml', 'styles.xml'):
            parse(check.read(name))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('backup', type=Path)
    parser.add_argument('corrente', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--origine', required=True, help='Nome foglio nel backup')
    parser.add_argument('--destinazione', required=True, help='Nome foglio da sostituire nel file corrente')
    args = parser.parse_args()
    paths = [p.resolve() for p in (args.backup, args.corrente, args.output)]
    if len(set(paths)) != 3:
        parser.error('Backup, corrente e output devono essere file distinti')
    temp_path = None
    try:
        with zipfile.ZipFile(paths[0]) as source, zipfile.ZipFile(paths[1]) as target:
            changes, count = transfer(source, target, args.origine, args.destinazione)
        # Prima valida il nuovo archivio; solo dopo sostituisce l'output esistente.
        with tempfile.NamedTemporaryFile(prefix='.ods_recupero_', suffix='.ods',
                                         dir=paths[2].parent, delete=False) as temp:
            temp_path = Path(temp.name)
        write_package(paths[1], temp_path, changes)
        os.replace(temp_path, paths[2])
        temp_path = None
    except Exception as exc:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        parser.exit(1, f'Errore: {exc}\n')
    print(f'Creato: {paths[2]}')
    print(f'Definizioni di stile/font/formato trasferite: {count}')
    print('Verifica in LibreOffice formule, commenti e formattazione prima di usare il file.')


if __name__ == '__main__':
    main()
