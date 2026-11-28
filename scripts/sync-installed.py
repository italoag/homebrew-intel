#!/usr/bin/env python3
"""Inventário local e migração para bottles Intel; sem dependência de jq."""
import argparse
from datetime import datetime, timezone
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import platform
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / '.work'
ENV = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE='1',
           HOMEBREW_NO_INSTALL_CLEANUP='1', HOMEBREW_NO_AUTOREMOVE='1',
           HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK='1')


def brew(*args, capture=True):
    return subprocess.run(['brew', *args], check=True, text=True, env=ENV,
                          stdout=subprocess.PIPE if capture else None).stdout


def info(name):
    # --formula evita carregar cask homônimo (ex.: reviewdog/tap tem ambos).
    return json.loads(brew('info', '--json=v2', '--formula', name))['formulae'][0]


def platform_check():
    if platform.system() != 'Darwin' or platform.machine() != 'x86_64':
        raise SystemExit('Execute em um Mac Intel nativo, fora de Rosetta.')
    version = subprocess.check_output(['sw_vers', '-productVersion'], text=True).strip()
    if version.split('.')[0] != '26' or brew('--prefix').strip() != '/usr/local':
        raise SystemExit('O tap fornecido exige macOS 26 e prefixo /usr/local.')


def classify(installed, upstream, own_tap=None):
    origin = installed.get('tap') or 'homebrew/core'
    files = ((upstream.get('bottle') or {}).get('stable') or {}).get('files') or {}
    exact = bool(files.get('tahoe') or files.get('all'))
    # Um Intel bottle antigo não implica que o brew irá rejeitá-lo em Tahoe.
    older = sorted(tag for tag in files if tag not in ('tahoe', 'all')
                   and not tag.startswith(('arm64_', 'x86_64_linux', 'aarch64_linux'))
                   and 'linux' not in tag)
    external = origin not in ('homebrew/core', own_tap)
    reason = None
    if external and upstream.get('full_name') != origin + '/' + installed['name']:
        reason = 'Fórmula renomeada/alias no tap de origem; revisar nome canônico.'
    elif upstream.get('disabled'):
        reason = 'Fórmula desabilitada upstream: ' + str(upstream.get('disable_reason') or '')
    elif not (upstream.get('urls') or {}).get('stable'):
        reason = 'Sem versão stable upstream.'
    elif not external and upstream.get('name') != installed['name']:
        reason = 'Fórmula renomeada/alias; revisar nome canônico.'
    return {'name': installed['name'], 'origin': origin, 'external': external,
            'package': origin + '/' + installed['name'] if external else installed['name'],
            'installed_versions': [v.get('version') for v in installed.get('installed', [])],
            'upstream_version': upstream.get('versions', {}).get('stable'),
            'has_tahoe_or_all': exact, 'older_intel_bottle_tags': older,
            'candidate': not exact and reason is None,
            'review': reason}


def scan(write_packages):
    platform_check()
    WORK.mkdir(exist_ok=True)
    installed = json.loads(brew('info', '--json=v2', '--installed'))['formulae']
    own_tap = None
    if (ROOT / 'snapshot.json').exists():
        own_tap = json.loads((ROOT / 'snapshot.json').read_text())['tap']
    rows = []
    for item in installed:
        print('Consultando versão atual de', item['full_name'], flush=True)
        origin = item.get('tap') or 'homebrew/core'
        if origin not in ('homebrew/core', own_tap):
            # Fórmula de tap de terceiros: avalia a definição no próprio tap.
            try:
                upstream = info(origin + '/' + item['name'])
            except subprocess.CalledProcessError:
                rows.append({'name': item['name'], 'origin': origin,
                             'candidate': False,
                             'review': 'Tap de origem não resolvido no sistema.'})
                continue
            rows.append(classify(item, upstream, own_tap))
            continue
        # Consulta core mesmo se o keg instalado já veio do nosso tap.
        try:
            upstream = info('homebrew/core/' + item['name'])
        except subprocess.CalledProcessError:
            rows.append({'name': item['name'], 'origin': item.get('tap'),
                         'candidate': False, 'review': 'Não resolvido em homebrew/core.'})
            continue
        rows.append(classify(item, upstream, own_tap))
    candidates = sorted(row['package'] for row in rows if row['candidate'])
    tap_lines = []
    for origin in sorted({row['origin'] for row in rows
                          if row['candidate'] and row.get('external')}):
        try:
            tap_dir = brew('--repository', origin).strip()
            remote = subprocess.check_output(
                ['git', '-C', tap_dir, 'remote', 'get-url', 'origin'], text=True).strip()
        except subprocess.CalledProcessError:
            remote = ''
        # O runner não tem chaves SSH; normaliza o remote para HTTPS público.
        remote = remote.replace('git@github.com:', 'https://github.com/')
        tap_lines.append(origin + (' ' + remote if remote else ''))
    taps_path = ROOT / 'taps.txt'
    if tap_lines or taps_path.exists():
        taps_path.write_text(''.join(line + '\n' for line in tap_lines))
        print('taps.txt atualizado:', len(tap_lines), 'taps externas.')
    report = {'created_at': datetime.now(timezone.utc).isoformat(),
              'criterion': 'Sem bottle tahoe ou all na definição stable atual de core',
              'installed': installed, 'results': rows, 'candidates': candidates}
    (WORK / 'intel-scan.json').write_text(json.dumps(report, indent=2) + '\n')
    (WORK / 'missing-tahoe-bottles.txt').write_text(''.join(n + '\n' for n in candidates))
    (WORK / 'review.txt').write_text(''.join(row['name'] + ': ' + row['review'] + '\n'
                                              for row in rows if row.get('review')))
    if write_packages:
        path = ROOT / 'packages.txt'
        previous = path.read_text() if path.exists() else ''
        configured = {line.split('#', 1)[0].strip() for line in previous.splitlines()}
        additions = [name for name in candidates if name not in configured]
        if additions:
            path.write_text(previous.rstrip() + '\n\n# Detectadas no inventário local\n' +
                            ''.join(name + '\n' for name in additions))
        print('packages.txt atualizado; entradas anteriores preservadas.')
    print(f'{len(installed)} instaladas; {len(candidates)} candidatas.')
    print('Lista: .work/missing-tahoe-bottles.txt; relatório: .work/intel-scan.json')
    print('Revisão: .work/review.txt. Nenhum pacote instalado foi alterado.')


def migration_plan(partial=False):
    platform_check()
    if not (ROOT / 'snapshot.json').exists() or not (WORK / 'intel-scan.json').exists():
        raise SystemExit('Execute scan e aguarde a publicação do snapshot antes de migrar.')
    snapshot = json.loads((ROOT / 'snapshot.json').read_text())
    scan_report = json.loads((WORK / 'intel-scan.json').read_text())
    tap = snapshot['tap']
    roots = scan_report['candidates']
    if not roots:
        raise SystemExit('Nenhuma candidata no inventário.')
    missing = set(roots) - set(snapshot['order'])
    if missing and not partial:
        raise SystemExit('A esteira ainda não publicou: ' + ', '.join(sorted(missing)))
    order_set = set(snapshot['order'])
    # Deps de membros vêm qualificadas para o tap; deps implícitas (ex.:
    # extrator .7z -> p7zip) seguem curtas e resolvem pelo keg instalado.
    core_set = {key for key in snapshot['order'] if '/' not in key}
    # Membro pendente não tem fórmula publicada no tap: brew deps não resolve.
    # Com --partial migra só quem tem o fechamento inteiro publicado.
    pending = {key.split('/')[-1] for key in snapshot.get('pending', [])}
    ready_roots = []
    blocked = {}
    deps_of = {}
    eligible = []
    for name in roots:
        short = name.split('/')[-1]
        # Com --partial, raiz fora do snapshot é pulada em vez de fatal:
        # ela não tem fórmula publicada e não pode migrar agora.
        if name in missing or short in {m.split('/')[-1] for m in missing}:
            blocked[short] = 'ainda não publicada pela esteira'
            continue
        if short in pending:
            blocked[short] = 'aguardando publicação pela esteira'
            continue
        eligible.append(name)

    def fetch_deps(name):
        short = name.split('/')[-1]
        try:
            return name, brew('deps', '--full-name', tap + '/' + short).split(), None
        except subprocess.CalledProcessError:
            return name, None, 'fórmula não resolve no tap'

    # brew deps é leitura pura: as chamadas paralelas derrubam minutos de
    # espera serial no plano (centenas de raízes).
    with ThreadPoolExecutor(max_workers=6) as pool:
        dep_results = list(pool.map(fetch_deps, eligible))
    for name, deps, err in dep_results:
        short = name.split('/')[-1]
        if err:
            blocked[short] = err
            continue
        deps_of[name] = deps
        missing_deps = sorted({dep.split('/')[-1] for dep in deps} & pending)
        if missing_deps:
            blocked[short] = 'deps pendentes: ' + ', '.join(missing_deps)
            continue
        ready_roots.append(name)
    if blocked and not partial:
        raise SystemExit('Aguardando publicação pela esteira: ' +
                         ', '.join(sorted(blocked)) +
                         '; ou migre o subconjunto pronto com migrate --partial.')
    closure = {tap + '/' + name.split('/')[-1] for name in ready_roots}
    for name in ready_roots:
        for dep in deps_of[name]:
            short = dep.removeprefix('homebrew/core/')
            if dep.startswith(tap + '/'):
                closure.add(dep)
            elif short in core_set:
                # Dep implícita (ex.: extrator .7z -> p7zip) resolve pelo nome
                # curto; o keg do tap a satisfaz na ordem do snapshot.
                closure.add(tap + '/' + short)
            else:
                # Dep fora do tap não bloqueia quando já está instalada ou
                # quando tem bottle despejável no core (ex.: `all`, que é
                # independente de plataforma): o brew a resolve sem compilar.
                try:
                    dep_info = info(short)
                except subprocess.CalledProcessError:
                    raise SystemExit('Dependência fora do tap: ' + dep +
                                     '; migração bloqueada.')
                files = (dep_info.get('bottle') or {}).get('stable', {}).get('files', {})
                if not dep_info.get('installed') and not files:
                    raise SystemExit('Dependência fora do tap e sem bottle: ' +
                                     dep + '; migração bloqueada.')
    short_set = {key.split('/')[-1] for key in order_set}
    if any(full.removeprefix(tap + '/') not in short_set for full in closure):
        raise SystemExit('Dependência fora do snapshot: migração bloqueada.')
    names = list(dict.fromkeys(key.split('/')[-1] for key in snapshot['order']
                               if tap + '/' + key.split('/')[-1] in closure))
    with ThreadPoolExecutor(max_workers=6) as pool:
        desired_infos = dict(zip(names, pool.map(lambda n: info(tap + '/' + n), names)))
    installed = json.loads(brew('info', '--json=v2', '--installed'))['formulae']
    installed_by_name = {item['name']: item for item in installed}
    pinned = set(brew('list', '--pinned').split())
    services = json.loads(brew('services', 'list', '--json'))
    active = [item['name'] for item in services
              if item.get('status') in ('started', 'scheduled') and item['name'] in names]
    if active:
        raise SystemExit('Pare os serviços antes da migração e faça backup dos dados: ' + ', '.join(active))
    base_url = 'https://github.com/' + tap.split('/')[0] + '/homebrew-' + tap.split('/')[1] + '/releases/download/' + snapshot['tag'] + '/'
    reused_shorts = {key.split('/')[-1] for key in snapshot.get('reused', [])}
    plan = []
    for name in names:
        current = installed_by_name.get(name)
        if name in pinned:
            raise SystemExit('Pacote fixado (pinned); revisar antes de migrar: ' + name)
        if (current and current.get('tap') not in (None, 'homebrew/core', tap)
                and (current.get('tap') or '') + '/' + name not in order_set):
            raise SystemExit('Mesmo nome instalado por outro tap: ' + name)
        if current and any(item.get('used_options') or str(item.get('version', '')).startswith('HEAD')
                           for item in current.get('installed', [])):
            raise SystemExit('Instalação HEAD/com opções exige revisão: ' + name)
        full = tap + '/' + name
        desired = desired_infos[name]
        files = ((desired.get('bottle') or {}).get('stable') or {}).get('files') or {}
        if name in reused_shorts:
            # Fórmula servida pelo bottle oficial do mantenedor (URL upstream);
            # aceita qualquer tag Intel que o brew possa despejar neste Mac.
            intel = {tag: item for tag, item in files.items()
                     if 'arm64' not in tag and 'aarch64' not in tag
                     and 'linux' not in tag}
            if not intel:
                raise SystemExit('Bottle reutilizado ausente: ' + full)
            plan.append({'name': name, 'full_name': full,
                         'action': 'reinstall' if current else 'install',
                         'previous_origin': current.get('tap') if current else None,
                         'previous_versions': [i.get('version') for i in current.get('installed', [])] if current else [],
                         'url': '', 'allowed_sha256': sorted({b['sha256'] for b in intel.values()})})
            continue
        bottle = files.get('tahoe') or files.get('all')
        if not bottle or not bottle['url'].startswith(base_url):
            raise SystemExit('Bottle do snapshot ausente: ' + full)
        plan.append({'name': name, 'full_name': full,
                     'action': 'reinstall' if current else 'install',
                     'previous_origin': current.get('tap') if current else None,
                     'previous_versions': [i.get('version') for i in current.get('installed', [])] if current else [],
                     'url': bottle['url'], 'sha256': bottle['sha256']})
    return snapshot, installed, plan, blocked


def migrate(apply, partial=False):
    if apply:
        # O clone local do tap precisa estar fresco: brew lê o sha256 do
        # bottle block da fórmula e divergência com o asset publicado aborta
        # o despejo no meio da migração (caso openjpeg).
        brew('update', capture=False)
    snapshot, installed, plan, blocked = migration_plan(partial)
    tap = snapshot['tap']
    # Pacotes já instalados a partir deste tap não precisam de migração:
    # atualizações futuras seguem pelo upgrade normal do brew.
    before = len(plan)
    plan = [item for item in plan if item['previous_origin'] != tap]
    skipped = before - len(plan)
    if skipped:
        print(f'{skipped} já migrados para {tap}; ignorados.')
    WORK.mkdir(exist_ok=True)
    (WORK / 'migration-plan.json').write_text(json.dumps(plan, indent=2) + '\n')
    for item in plan:
        print(f"{item['action']:9} {item['full_name']} (origem anterior: {item['previous_origin']})")
    if blocked:
        print(f'{len(blocked)} candidatas ainda bloqueadas:')
        for name in sorted(blocked):
            print(f'  {name}: {blocked[name]}')
    if not apply:
        print('Plano salvo; nenhum pacote alterado. Para executar: migrate --apply')
        return
    backup = WORK / ('migration-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    backup.mkdir()
    (backup / 'installed-before.json').write_text(json.dumps(installed, indent=2) + '\n')
    (backup / 'plan.json').write_text(json.dumps(plan, indent=2) + '\n')
    # Preserva a situação atual enquanto faz download e verifica TODOS os assets.
    for item in plan:
        brew('fetch', '--force-bottle', item['full_name'], capture=False)
        cache = Path(brew('--cache', '--force-bottle', item['full_name']).strip())
        with cache.open('rb') as stream:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        allowed = item.get('allowed_sha256') or [item['sha256']]
        if digest.hexdigest() not in allowed:
            raise SystemExit('Download/checksum inválido; nenhuma reinstalação iniciada.')
    log = []
    for item in plan:
        # Reinstall mantém backup temporário do keg; evita desinstalação em massa.
        args = [item['action'], '--force-bottle']
        if item['action'] == 'reinstall':
            args.extend(['--force', '--no-ask'])
        args.append(item['full_name'])
        try:
            brew(*args, capture=False)
        except subprocess.CalledProcessError:
            # Dep qualificada misturada com dep curta de fórmula antiga faz o
            # brew travar o mesmo keg duas vezes ("already locked"). O plano já
            # garante a ordem das deps: recria o keg sem resolver deps.
            if item['action'] == 'reinstall':
                brew('uninstall', '--ignore-dependencies', item['name'],
                     capture=False)
            try:
                brew('install', '--force-bottle', '--ignore-dependencies',
                     item['full_name'], capture=False)
            except subprocess.CalledProcessError:
                # Keg despejado mas o link bateu em arquivo/symlink alheio
                # (ex.: docker-compose criado pelo Docker Desktop).
                brew('link', '--overwrite', item['name'], capture=False)
        actual = info(item['full_name'])
        receipts = actual.get('installed') or []
        if not receipts:
            raise SystemExit('Verificação de instalação por bottle falhou: ' + item['full_name'])
        # Confira a origem real nas receipts; a definição consultada sozinha não prova migração.
        active_prefix = Path(brew('--prefix', item['full_name']).strip())
        receipt = json.loads((active_prefix / 'INSTALL_RECEIPT.json').read_text())
        if not receipt.get('poured_from_bottle'):
            raise SystemExit('Receipt não indica instalação por bottle: ' + item['full_name'])
        if receipt.get('source', {}).get('tap') != snapshot['tap']:
            raise SystemExit('Receipt não indica o tap esperado: ' + item['full_name'])
        brew('linkage', '--test', item['full_name'], capture=False)
        log.append(item['full_name'])
        (backup / 'completed.json').write_text(json.dumps(log, indent=2) + '\n')
    print('Migração concluída. Registros em', backup)
    print('Checks automáticos de dependentes ficaram desativados neste processo.')
    print('Avalie brew linkage --test nos demais aplicativos que usam estas bibliotecas.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    scanner = sub.add_parser('scan')
    scanner.add_argument('--write-packages', action='store_true')
    migration = sub.add_parser('migrate')
    migration.add_argument('--apply', action='store_true')
    migration.add_argument('--partial', action='store_true',
                           help='migra só as candidatas com fechamento já publicado')
    args = parser.parse_args()
    if args.command == 'scan':
        scan(args.write_packages)
    else:
        migrate(args.apply, args.partial)


if __name__ == '__main__':
    main()
