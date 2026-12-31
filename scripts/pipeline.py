#!/usr/bin/env python3
"""Esteira paralela de bottles Intel para macOS Tahoe em GitHub Actions.

Subcomandos:
  plan     — inventário do fechamento, fingerprints por fórmula, particiona
             em shards e garante o release rolante tahoe-bottles.
  build N  — processa os membros do shard N: baixa bottles reutilizados,
             compila o que falta e publica cada bottle/metadado ao concluir.
  publish  — mescla os manifestos dos shards, monta Formula/, limpa assets
             órfãos e promove o snapshot para main.

Bottles e manifestos moram no release tahoe-bottles; qualquer trabalho já
publicado sobrevive a timeout/falha, e a run seguinte refaz só o que falta.
"""
import atexit
import functools
import hashlib
import heapq
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / '.work'
TAG = 'tahoe-bottles'  # release rolante: assets persistem entre runs (retomada)
# Raiz do tap gerado: o CI usa o próprio checkout; o modo local usa uma cópia
# em .work para não sujar o working tree do usuário.
TAP_ROOT = ROOT
# Clone do tap guardado em <tap>.orig enquanto o build usa o symlink para o
# checkout; restore_tap() devolve no fim.
_tap_backup = None
# Casa com os 5 runners macos-26-intel simultâneos da conta: um shard a mais
# ficaria na fila até um terminar e o run só fecharia com os outros ociosos.
SHARDS = 5
# O job do GitHub morre em 6h (timeout-minutes no workflow) e leva junto o
# membro em voo; parar de pegar membros novos antes preserva o trabalho já
# publicado e libera o runner para o shard na fila. O restante retoma na run
# seguinte (fragmentos por membro servem de checkpoint).
BUILD_BUDGET_SECONDS = 5 * 3600
HEAVY = (('llvm', 40), ('lld', 40), ('rust', 45), ('openjdk', 35), ('gcc', 30),
         ('qt', 30), ('node', 30), ('ffmpeg', 25), ('go', 25), ('gtk', 20),
         ('boost', 20), ('emacs', 20), ('python@', 15), ('postgresql', 15),
         ('mysql', 15), ('ruby', 15))
# Ferramentas de build: aparecem como dep de quase todo o catálogo, mas não
# mudam o binário produzido. Ficam fora do fingerprint (ver member_fps).
BUILD_TOOLS = {'pkgconf', 'pkg-config', 'cmake', 'ninja', 'meson', 'autoconf',
               'automake', 'libtool', 'm4'}
# Membros que não cabem no limite de 6h do job: o llvm do core é um PGO de
# três estágios (~10h nesta classe de hardware) e node já morreu no timeout em
# make install depois de horas de fila/compilação. O shard do CI não os tenta;
# eles saem no builder dedicado (modo local). O bottle já publicado continua
# servindo: wait_for_publish adota pelo asset, sem olhar o fingerprint.
CI_UNBUILDABLE = {'llvm', 'node'}


class Skipped(Exception):
    # Modo local: membro já instalado na máquina; o build não pode desinstalar
    # kegs do usuário (conflito de tap ou rebuild exigiriam removê-los).
    pass


class Deferred(Exception):
    # Membro adiado para a segunda passada: alguma dependência do build_set
    # ainda não foi publicada pelo shard dono. Compilar localmente duplicaria
    # a fórmula em N shards (llvm ×5, z3 ×2) — a dep sai do dono e a segunda
    # passada (ou a próxima run) encontra o bottle pronto.
    pass


def heavy(name):
    # Exato ou versionado (llvm, llvm@21): substring marcaria falsos pesados
    # como gonzo (go), rustscan (rust), gobject-introspection e
    # ffmpegthumbnailer, inflando pesos e atrasando a fila.
    return any(name == pattern or name.startswith(pattern + '@')
               for pattern, _ in HEAVY)


def member_weight(name, graph, build_set):
    if name not in build_set:
        return 1  # só despeja um bottle existente
    for pattern, weight in HEAVY:
        if name == pattern or name.startswith(pattern + '@'):
            return weight
    return 2 + len(graph[name])


def heavy_ancestors(order, graph):
    # Ancestrais PESADOS transitivos de cada membro: é a análise que permite
    # clusterizar a cadeia inteira (fish -> libssh2 -> llvm) no shard dono do
    # llvm. Afinidade por dep direta não enxerga isso e espalha os dependentes.
    memo = {}
    def walk(name):
        if name not in memo:
            acc = set()
            for dep in graph[name]:
                if heavy(dep):
                    acc.add(dep)
                acc |= walk(dep)
            memo[name] = acc
        return memo[name]
    return {name: walk(name) for name in order}


def cross_shard_dependents(shards, graph, build_set):
    # Quantos membros de OUTROS shards dependem (transitivamente) deste. A dep
    # compartilhada sai cedo na fila do shard dono: como só o dono compila,
    # deixá-la para o fim do orçamento trava os outros shards por uma run
    # inteira esperando um bottle barato.
    shard_of = {name: i for i, shard in enumerate(shards) for name in shard}
    users = {}
    for name, deps in graph.items():
        for dep in deps:
            users.setdefault(dep, set()).add(name)
    memo = {}
    def dependents(name):
        if name not in memo:
            acc, stack = set(), [name]
            while stack:
                for user in users.get(stack.pop(), ()):
                    if user not in acc:
                        acc.add(user)
                        stack.append(user)
            memo[name] = acc
        return memo[name]
    return {name: sum(1 for user in dependents(name)
                      if user in build_set and shard_of.get(user) != shard_of.get(name))
            for name in build_set}


def prioritize(shards, graph, build_set):
    # Jornada: pesados primeiro (senão o orçamento de 5h cortaria justamente
    # llvm/rust, que ficariam atrás das deps leves na ordem topológica), mas
    # só entre os membros JÁ DISPONÍVEIS (deps internas do shard resolvidas).
    # Ordenar por (peso, profundidade) sem essa restrição fura a topologia:
    # rust (pesado) vinha antes de cmake/python@3.15 e a dep era compilada
    # como dependência e recompilada depois como membro — dois builds da
    # mesma fórmula no mesmo shard.
    depth = {}
    ancestors = {}
    def walk(name):
        if name not in depth:
            acc, top = set(), 0
            for dep in graph[name]:
                dep_depth, dep_ancestors = walk(dep)
                acc.add(dep)
                acc |= dep_ancestors
                top = max(top, dep_depth)
            depth[name] = 1 + top
            ancestors[name] = acc
        return depth[name], ancestors[name]
    for shard in shards:
        for name in shard:
            walk(name)
    blocking = cross_shard_dependents(shards, graph, build_set)
    ordered = []
    for shard in shards:
        members = set(shard)
        # Ancestrais TRANSITIVOS dentro do shard: ruby -> rust -> llvm não tem
        # aresta direta, mas o llvm precisa sair antes ou o ruby é adiado sem
        # necessidade na primeira passada.
        remaining = {name: ancestors[name] & members for name in shard}
        done = set()
        order = []
        while remaining:
            ready = [name for name, deps in remaining.items() if deps <= done]
            if not ready:
                # Ciclo: topo() já falha antes em ciclo real; aqui só evita
                # perder membros caso um grafo parcial chegue assim.
                ready = list(remaining)
            best = min(ready, key=lambda n: (not heavy(n), -blocking.get(n, 0),
                                             depth[n],
                                             -member_weight(n, graph, build_set)))
            order.append(best)
            done.add(best)
            remaining.pop(best)
        ordered.append(order)
    return ordered


class ApiError(RuntimeError):
    def __init__(self, code, path, body):
        super().__init__(f'GitHub API {code} em {path}: {body[:500]}')
        self.code = code


def run(*args, cwd=None, capture=False):
    print('+', ' '.join(map(str, args)), flush=True)
    if capture:
        return subprocess.run(list(map(str, args)), cwd=cwd or ROOT, check=True,
                              text=True, stdout=subprocess.PIPE).stdout
    subprocess.run(list(map(str, args)), cwd=cwd or ROOT, check=True)


def retry(*args, attempts=3, delay=15):
    # Setup depende de rede (clone de taps, update): um DNS/transporte
    # transitório não pode derrubar o plan ou o shard inteiro.
    for attempt in range(attempts):
        try:
            return run(*args)
        except subprocess.CalledProcessError:
            if attempt == attempts - 1:
                raise
            print(f'Falha transitória (tentativa {attempt + 1}/{attempts}); '
                  'retentando', flush=True)
            time.sleep(delay)


def clean_ci_runner():
    # A imagem do runner traz dezenas de fórmulas. Se uma delas migrou de
    # formula para cask (azure-cli), o brew update instala o cask e resolve as
    # deps fora do tap — chegou a compilar openssl@4 em todos os shards. Na VM
    # descartável, limpar antes do update impede qualquer migração automática.
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        return
    installed = run('brew', 'list', '--formula', capture=True).split()
    if installed:
        run('brew', 'uninstall', '--force', '--ignore-dependencies', *installed)


def brew_update():
    # Clone do Homebrew pode não ter refs remotas (origin/main ausente): o
    # update falha e derrubaria plan/shard. Repara com fetch e retenta.
    try:
        retry('brew', 'update')
    except subprocess.CalledProcessError:
        print('brew update falhou; reparando refs do repositório do brew',
              flush=True)
        brew_repo = Path(run('brew', '--repository', capture=True).strip())
        run('git', 'fetch', 'origin', cwd=brew_repo)
        retry('brew', 'update')


def deps(name, annotate=False):
    # Dependências de teste fazem parte do fechamento para permitir brew test.
    # --formula evita carregar cask homônimo (ex.: reviewdog/tap). --annotate
    # marca [build]/[test] e permite separar o que afeta o binário instalado.
    args = ['brew', 'deps', '--formula', '--direct', '--full-name',
            '--include-build', '--include-test']
    if annotate:
        args.append('--annotate')
    # Uma dependência por linha; com --annotate o sufixo "[build]" contém
    # espaço e split() o separaria como se fosse outra dependência.
    return run(*args, name, capture=True).splitlines()


def split_annotated_dep(line):
    # `brew deps --annotate` termina deps não-runtime com um ou mais sufixos:
    # "python@3.15 [build]", "... [test]" ou "... [build] [test]". O nome de
    # fórmula nunca contém espaço, então o primeiro token é sempre a dep.
    match = re.fullmatch(r'([^\s]+)((?:\s+\[[^\]]+\])+)', line)
    if not match:
        return line, set()
    tags = {tag for annotation in re.findall(r'\[([^\]]+)\]', match.group(2))
            for tag in re.split(r'[\s,]+', annotation) if tag}
    return match.group(1), tags


def formula_info(name):
    # --formula evita carregar cask homônimo (ex.: reviewdog/tap tem ambos; o
    # cask usa DSL deprecado que aborta a carga em modo desenvolvedor).
    return json.loads(run('brew', 'info', '--json=v2', '--formula', name,
                          capture=True))['formulae'][0]


def canonical(name, external_taps=()):
    name = name.removeprefix('homebrew/core/')
    if '/' in name:
        if name.count('/') == 2 and name.rsplit('/', 1)[0] in external_taps:
            return name
        raise RuntimeError('Dependência externa ou nome inválido: ' + name)
    if not re.fullmatch(r'[a-z0-9][a-z0-9+_.@-]*', name):
        raise RuntimeError('Dependência externa ou nome inválido: ' + name)
    return name


def short_name(key):
    return key.split('/')[-1]


def dep_substitutions():
    # dep-substitutions.json na raiz: upstream quebrou a dep para Intel
    # (openjdk virou arm64-only no jdk27): qualquer fórmula que dependa dele
    # resolve para o LTS versionado que ainda compila nesta plataforma.
    path = ROOT / 'dep-substitutions.json'
    if not path.is_file():
        return {}
    return json.loads(path.read_text())


def substitute_dep(dep, subs):
    short = dep.removeprefix('homebrew/core/')
    if '/' in short:
        return dep
    return subs.get(short, dep)


def extra_deps(name):
    # Patches/<short>/extra-deps.txt: deps que o upstream não declara mas o
    # binário linka (ex.: p11-kit -> libintl do gettext). Sem a declaração o
    # brew linkage --test reprova o bottle como "undeclared dependency". Uma
    # dep por linha, nome curto upstream; entra no grafo (cascata de fp) e na
    # fórmula gerada. Se o upstream passar a declarar, vira no-op inofensivo.
    path = ROOT / 'Patches' / short_name(name) / 'extra-deps.txt'
    if not path.is_file():
        return []
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.startswith('#')]


def topo(roots, graph):
    order, active, done = [], set(), set()
    def visit(name):
        if name in done:
            return
        if name in active:
            raise RuntimeError('Ciclo de dependências incluindo ' + name)
        active.add(name)
        for dep in graph[name]:
            visit(dep)
        active.remove(name)
        done.add(name)
        order.append(name)
    for root in roots:
        visit(root)
    return order


def transform(source, tap, names, keep_bottle=False, lookup=None):
    # O bloco bottle canônico é delimitado por end com a mesma indentação. Quando a
    # versão atual já tem bottle Intel do mantenedor, o bloco oficial é preservado.
    if not keep_bottle:
        source = re.sub(r'(?ms)^  bottle do\n.*?^  end\n', '', source)
        if re.search(r'^\s*bottle\b', source, re.M):
            raise RuntimeError('Formato de bottle não suportado; revisar importação.')
    # no_autobump! só é permitido em taps oficiais; metadado de manutenção upstream.
    source = re.sub(r'(?m)^\s*no_autobump![^\n]*\n', '', source)
    # disable! faz o brew recusar o install: o tap preserva versões que o
    # upstream desabilitou, então a diretiva não pode viajar na cópia.
    source = re.sub(r'(?m)^\s*disable![^\n]*\n', '', source)
    lookup = lookup or {}
    pattern = r'((?:depends_on|uses_from_macos)\s+|Formula\[)([\"\x27])([^\"\x27]+)\2'
    def replace(match):
        raw = match[3]
        member = raw if raw in names else raw.removeprefix('homebrew/core/')
        member = lookup.get(member, member)  # alias/nome antigo -> membro canônico
        if '/' not in member:
            member = dep_substitutions().get(member, member)
        if member not in names and '/' not in member:
            # Nome curto que só um tap externo autorizado fornece no fechamento
            # (depends_on "x" resolvendo para owner/tap/x): qualifica para o
            # tap gerado porque a origem não existe fora do plano.
            member = next((c for c in names if c.endswith('/' + member)), member)
        if member not in names:
            return match[0]
        # Deps de membros são SEMPRE qualificadas para o tap gerado. Nome curto
        # resolve no homebrew/core ("never ambiguous"), e a versão upstream
        # diverge do keg publicado: o brew então tenta instalar a dep resolvida
        # no core e morre com "already installed from italoag/intel!" ou
        # "cannot be installed from bottle" (sem sha tahoe Intel upstream).
        target = tap + '/' + short_name(member)
        return match[1] + match[2] + target + match[2]
    source = re.sub(pattern, replace, source)
    # Com deps qualificadas dep.name retorna "italoag/intel/x": código upstream
    # que casa nomes curtos (python@*/rust procuram openssl@/llvm@ nos deps)
    # quebraria — normaliza as leituras para o nome curto esperado.
    source = re.sub(r'deps\.map\(&:name\)',
                    'deps.map { |d| d.name.split("/").last }', source)
    source = re.sub(r'\b(?:dep|dependency)\.name\b',
                    lambda m: m.group(0) + '.split("/").last', source)
    return source


def api(path, data=None, binary=False, method=None):
    base = 'https://uploads.github.com' if binary else 'https://api.github.com'
    body = data if binary else (json.dumps(data).encode() if data is not None else None)
    req = urllib.request.Request(base + path, data=body,
                                 method=method or ('POST' if body is not None else 'GET'))
    req.add_header('Authorization', 'Bearer ' + os.environ['GITHUB_TOKEN'])
    req.add_header('Accept', 'application/vnd.github+json')
    if binary:
        req.add_header('Content-Type', 'application/octet-stream')
    elif body is not None:
        req.add_header('Content-Type', 'application/json')
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                return json.loads(res.read() or b'null')
        except urllib.error.HTTPError as err:
            # Status HTTP é resposta real (404, 422...): propaga como ApiError;
            # só 5xx merece retentativa por ser falha transitória do servidor.
            if err.code < 500 or attempt == 2:
                raise ApiError(err.code, path,
                               err.read().decode(errors='replace'))
            time.sleep(5 * (attempt + 1))
        except (OSError, http.client.HTTPException):
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


@functools.lru_cache(maxsize=1)
def repo():
    explicit = os.environ.get('GITHUB_REPOSITORY')
    if explicit:
        return explicit.lower()
    # Fora do CI (modo local): deriva do remoto git do checkout.
    remotes = run('git', 'remote', capture=True).split()
    for name in ('origin', 'default', *remotes):
        if name not in remotes:
            continue
        url = run('git', 'remote', 'get-url', name, capture=True).strip()
        match = re.search(r'github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?$', url)
        if match:
            return f'{match.group(1)}/{match.group(2)}'.lower()
    raise RuntimeError('GITHUB_REPOSITORY ausente e remoto git não reconhecido.')


def release_for_tag(create=False):
    try:
        return api('/repos/' + repo() + '/releases/tags/' + TAG)
    except ApiError as err:
        if err.code != 404 or not create:
            raise
    return api('/repos/' + repo() + '/releases', {
        'tag_name': TAG, 'target_commitish': 'main',
        'name': 'Intel Tahoe bottles', 'prerelease': True,
        'body': 'Bottles Intel macOS 26. Assets acumulam entre runs; '
                'manifest.json registra o fingerprint publicado por fórmula.'})


_release_assets_cache = {}
# O release já passa de 900 assets (~10 páginas por listagem). Sem cache curto,
# cada adoção/espera de dep em 5 shards repetia essa paginação e a run batia o
# rate limit da instalação em ~1h. 5min é suficientemente fresco porque o pior
# efeito de não enxergar um asset novo é adiar o membro; nunca compila duplicado.
# Também cobre o loop de espera de 2min, que com TTL menor continuaria paginando.
RELEASE_ASSETS_TTL = 300


def invalidate_release_assets(release_id):
    _release_assets_cache.pop(release_id, None)


def release_assets(release_id):
    now = time.monotonic()
    cached = _release_assets_cache.get(release_id)
    if cached and now - cached[0] < RELEASE_ASSETS_TTL:
        return list(cached[1])
    assets, page = [], 1
    while True:
        batch = api(f'/repos/{repo()}/releases/{release_id}/assets'
                    f'?per_page=100&page={page}')
        if not batch:
            _release_assets_cache[release_id] = (now, list(assets))
            return assets
        assets.extend(batch)
        page += 1


def download(url, attempts=4, dest=None):
    # Downloads passam por CDN do GitHub: quedas transitórias de conexão
    # (RemoteDisconnected, reset, timeout) não podem derrubar o shard.
    req = urllib.request.Request(url)
    req.add_header('Authorization', 'Bearer ' + os.environ['GITHUB_TOKEN'])
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                if dest is None:
                    return res.read()
                with open(dest, 'wb') as stream:
                    shutil.copyfileobj(res, stream)
                return dest
        except urllib.error.HTTPError as err:
            # 404/403 são respostas reais (asset ausente, sem acesso): falha
            # na hora para os fallbacks de strip/source-build agirem.
            if err.code < 500 or attempt == attempts - 1:
                raise
            time.sleep(5 * (attempt + 1))
        except (OSError, http.client.HTTPException):
            if attempt == attempts - 1:
                raise
            time.sleep(5 * (attempt + 1))


def fetch_if_present(url):
    # Asset listado pela API mas indisponível na CDN: janela entre o DELETE e o
    # re-upload de mesmo nome (upload_asset) ou lag de propagação. Nos caminhos
    # oportunistas (adotar/fragmentos) a ausência degrada para o fallback local
    # em vez de derrubar o membro com 404.
    try:
        return download(url)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def upload_asset(release_id, path, name=None):
    path = Path(path)
    name = name or path.name
    endpoint = (f'/repos/{repo()}/releases/{release_id}/assets?name=' +
                urllib.parse.quote(name))
    try:
        uploaded = api(endpoint, path.read_bytes(), binary=True)
        invalidate_release_assets(release_id)
        return uploaded
    except ApiError as err:
        if err.code != 422:
            raise
    # 422 significa que o asset existe agora; ignora cache para achar o id real.
    invalidate_release_assets(release_id)
    # Substitui asset de mesmo nome (versão anterior já substituída no manifesto).
    for asset in release_assets(release_id):
        if asset['name'] == name:
            api(f"/repos/{repo()}/releases/assets/{asset['id']}", method='DELETE')
            break
    uploaded = api(endpoint, path.read_bytes(), binary=True)
    invalidate_release_assets(release_id)
    return uploaded


def load_manifest(release):
    for asset in release_assets(release['id']):
        if asset['name'] == 'manifest.json':
            fetched = fetch_if_present(asset['browser_download_url'])
            return json.loads(fetched) if fetched else {}
    return {}


_manifest_cache = {}


def combined_manifest(release, assets=None, ttl=600, fps=None):
    # Manifesto principal + fragmentos dos shards: retrato combinado do que já
    # foi publicado. Cache de 10min: adopt consulta a cada membro (~80x) e sem
    # cache estouraria o rate limit do token; bottles publicados por outros
    # shards aparecem com atraso máximo do TTL — na pior hipótese a dep compila
    # localmente em vez de despejar (correto, só menos eficiente).
    #
    # Merge fp-aware (quando o caller passa o fps do plan): membros migram de
    # shard entre runs e cada fragmento acumula entradas de todas as runs —
    # o certifi tinha o fp correto em manifest-1/2 mas fps podres em
    # manifest-0/4, e o merge "último ganha" deixava a entrada velha sombrear
    # a boa, fazendo o plan reconstruir para sempre quem já tinha publicado.
    # Uma entrada com o fp do plan é sempre preferível a uma sem; entre duas
    # iguais nesse critério tanto faz (o fp é o endereço do conteúdo).
    assets = assets if assets is not None else release_assets(release['id'])
    now = time.monotonic()
    cached = _manifest_cache.get('data')
    if fps is None and cached is not None and now - _manifest_cache['t'] < ttl:
        return dict(cached)
    fp_by_short = ({short_name(k): v for k, v in fps.items()}
                   if fps is not None else None)
    manifest = dict(load_manifest(release))
    for asset in assets:
        if re.fullmatch(r'manifest-(?:\d+|local)\.json', asset['name']):
            fetched = fetch_if_present(asset['browser_download_url'])
            if fetched:
                for key, entry in json.loads(fetched).items():
                    current = manifest.get(key)
                    if (fp_by_short is not None and current is not None
                            and key in fp_by_short
                            and current.get('fp') == fp_by_short[key]
                            and entry.get('fp') != fp_by_short[key]):
                        continue
                    manifest[key] = entry
    if fps is None:
        _manifest_cache.update({'t': now, 'data': dict(manifest)})
    return manifest


def strip_bottle_block(source):
    # Remove o bloco bottle: sem ele o brew compila da fonte em vez de baixar —
    # usado quando o asset referenciado não existe no release (evita 404).
    stripped = re.sub(r'(?ms)^  bottle do\n.*?^  end\n', '', source)
    return stripped if 'bottle do' not in stripped else source


# Tag de plataforma nos nomes de bottle; o pipeline só publica Intel Tahoe.
BOTTLE_TAG = 'tahoe'
ARCHIVE_SUFFIXES = ('.tar.gz', '.tar.bz2', '.tar.xz', '.tar.zst', '.tgz', '.zip')


def formula_version(source):
    # Versão que entra no nome do bottle: explícita ou derivada do basename da
    # URL estável (z3-5.4.1.tar.gz -> 5.4.1). None quando não dá para saber.
    # `version` só no nível da classe: o bloco livecheck também declara
    # version (z3 tem `version "12"` lá dentro) e não é a versão do bottle.
    # `url` aceita 4 espaços porque fórmula com `stable do` declara lá (llvm).
    match = re.search(r'^  version "([^"]+)"', source, re.M)
    if match:
        return match.group(1)
    match = re.search(r'^ {2,4}url "([^"]+)"', source, re.M)
    if not match:
        return None
    name = urllib.parse.urlparse(match.group(1)).path.rsplit('/', 1)[-1]
    for suffix in ARCHIVE_SUFFIXES:
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break
    match = re.search(r'\d+(?:\.\d+)+', name)
    return match.group(0) if match else None


def bottle_assets(source, short):
    # Assets que o bloco bottle referencia: url explícita ou o nome que o brew
    # deriva de <short>-<versão>[_revisão].<tag>.bottle.tar.gz quando não há
    # url. A revisão entra no nome (libgit2 1.9.7 com revision 2 publica
    # libgit2-1.9.7_2): omiti-la fazia o bloco válido parecer órfão e o
    # publish removia um bottle que existia. None = sem bloco ou impossível
    # de resolver (não dá para validar).
    block = re.search(r'(?ms)^  bottle do\n(.*?)^  end\n', source)
    if not block:
        return None
    explicit = re.findall(r'^\s+url "([^"]+)"', block.group(1), re.M)
    if explicit:
        return {urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
                for url in explicit}
    version = formula_version(source)
    if not version:
        return None
    revision = re.search(r'^  revision (\d+)\s*$', source, re.M)
    suffixes = [f'_{revision.group(1)}'] if revision else []
    suffixes.append('')
    return {f'{short}-{version}{suffix}.{tag}.bottle.tar.gz'
            for suffix in suffixes
            for tag in (BOTTLE_TAG, 'all')}


def bottle_block_missing(source, short, asset_names):
    # O .rb aponta para um bottle NOSSO que não existe no release? Bloco sem
    # url deriva a URL da versão atual: graft de um bloco antigo sobre fonte
    # nova (z3 5.4.0 -> 5.4.1) gera 404 e cada shard cai para compilar a
    # fórmula — justamente a duplicação que o dono único deveria evitar.
    # Bottle de terceiro (fórmula reutilizada, ghcr.io) não é nosso asset e
    # por definição não estaria em asset_names: não há o que validar.
    block = re.search(r'(?ms)^  bottle do\n(.*?)^  end\n', source)
    if not block or f'releases/download/{TAG}' not in block.group(1):
        return False
    assets = bottle_assets(source, short)
    return bool(assets) and not (assets & set(asset_names))


def bottle_matches_version(source, short, asset):
    # O nome do asset embute a versão publicada (libgit2-1.9.7_2.tahoe...).
    # Se a fórmula continua na mesma versão, o bottle corresponde a ela e o
    # que mudou foi só o fingerprint (bump de dep): reconstruir seria
    # trabalho perdido — é o modelo do próprio Homebrew, que não recompila
    # bottle quando uma dependência sobe de patch.
    if not asset or not asset.startswith(short + '-'):
        return False
    version = formula_version(source)
    if not version:
        return False
    revision = re.search(r'^  revision (\d+)\s*$', source, re.M)
    expected = f'{version}_{revision.group(1)}' if revision else version
    return asset[len(short) + 1:].startswith(expected + '.')


def embedded_install_receipt(archive):
    # O receipt do bottle registra o commit do tap usado na compilação. Ele é
    # a âncora que permite provar que patches externos (não embutidos no
    # tarball) continuam byte-a-byte os mesmos.
    try:
        with tarfile.open(archive, 'r:gz') as tar:
            member = next((item for item in tar.getmembers()
                           if item.isfile()
                           and item.name.endswith('/INSTALL_RECEIPT.json')), None)
            if member is None:
                return None
            payload = tar.extractfile(member)
            if payload is None:
                return None
            return json.loads(payload.read())
    except (tarfile.TarError, OSError, EOFError, UnicodeDecodeError,
            json.JSONDecodeError):
        return None


def embedded_bottle_formula(archive, short):
    # Todo bottle produzido pelo brew carrega em .brew/<nome>.rb a fórmula
    # exata usada na compilação. Essa evidência é muito melhor que o nome do
    # asset: prova que nenhum bump revisionless/build flag mudou desde então.
    try:
        with tarfile.open(archive, 'r:gz') as tar:
            candidates = [member for member in tar.getmembers()
                          if member.isfile() and '/.brew/' in member.name
                          and member.name.endswith('.rb')]
            if not candidates:
                return None
            wanted = '/.brew/' + short + '.rb'
            member = next((item for item in candidates
                           if item.name.endswith(wanted)), None)
            if member is None:
                return None
            payload = tar.extractfile(member)
            if payload is None:
                return None
            return payload.read().decode()
    except (tarfile.TarError, OSError, EOFError, UnicodeDecodeError):
        return None


def external_patch_refs(source):
    # Qualquer `file "..."` em nível de fórmula torna a fonte embutida
    # insuficiente: o conteúdo referenciado não entra no tarball. A regex é
    # intencionalmente conservadora — um falso positivo só causa rebuild.
    return re.findall(r'(?m)^\s*file\s+"([^"]+)"', source)


def git_file_at_commit(commit, rel):
    return subprocess.check_output(['git', 'show', f'{commit}:{rel}'],
                                   cwd=ROOT, stderr=subprocess.DEVNULL)


def external_patch_contents_unchanged(source, archive):
    refs = external_patch_refs(source)
    if not refs:
        return True
    receipt = embedded_install_receipt(archive)
    commit = ((receipt or {}).get('source') or {}).get('tap_git_head')
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit):
        return False
    try:
        subprocess.check_call(['git', 'cat-file', '-e', commit + '^{commit}'],
                              cwd=ROOT, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
        for rel in refs:
            current_path = TAP_ROOT / rel
            if not current_path.is_file():
                return False
            if current_path.read_bytes() != git_file_at_commit(commit, rel):
                return False
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def published_bottle_matches_formula(short, entry, asset_names, source,
                                     expected_fp=None):
    # A prova normal é o fingerprint do plan: ele amarra fonte + fechamento
    # de deps. Membros fora do orçamento do CI (llvm) aceitam também o bottle
    # da mesma versão com fp antigo — compromisso deliberado, porque o CI não
    # consegue reconstruí-los; fora desse caso, versão igual NÃO certifica
    # ABI quando uma dependência mudou.
    if entry.get('reused'):
        return True
    asset = entry.get('asset')
    if not asset or asset not in asset_names:
        return False
    if expected_fp and entry.get('fp') == expected_fp:
        return True
    return bool(short in CI_UNBUILDABLE and source and
                bottle_matches_version(source, short, asset))


def forced_file_members():
    # Membros listados em rebuild.txt: o plan os força para o build_set, mas o
    # modo local pode rodar sobre um plan.json antigo que ainda os tinha como
    # publicados — a mesma lista precisa valer aqui.
    forced_file = ROOT / 'rebuild.txt'
    if not forced_file.is_file():
        return set()
    return {line.split('#', 1)[0].strip()
            for line in forced_file.read_text().splitlines()} - {''}


def local_rebuild_targets():
    # Rebuild local explícito: só o que o operador listou em
    # PIPELINE_LOCAL_REBUILD é desinstalado. rebuild.txt é do CI e vale para a
    # fila inteira — usá-lo aqui desinstalaria kegs da máquina sem pedido.
    raw = os.environ.get('PIPELINE_LOCAL_REBUILD') or ''
    return {name.strip() for name in raw.split(',')} - {''}


def local_forced_shorts():
    # No builder dedicado, rebuild.txt (intenção do CI) e PIPELINE_LOCAL_REBUILD
    # (intenção do operador) precisam entrar no build_set mesmo quando o plano
    # já considerava o membro publicado.
    return forced_file_members() | local_rebuild_targets()


def checks():
    # O modo local (PIPELINE_ALLOW_LOCAL=1) constrói numa máquina própria e
    # publica no mesmo release; não desinstala kegs da máquina.
    if (os.environ.get('GITHUB_ACTIONS') != 'true'
            and os.environ.get('PIPELINE_ALLOW_LOCAL') != '1'):
        raise RuntimeError('Este programa remove pacotes do runner; execução local bloqueada.')
    if run('uname', '-m', capture=True).strip() != 'x86_64':
        raise RuntimeError('Arquitetura diferente de x86_64.')
    if run('sw_vers', '-productVersion', capture=True).split('.')[0] != '26':
        raise RuntimeError('Sistema diferente de macOS 26.')
    if run('brew', '--prefix', capture=True).strip() != '/usr/local':
        raise RuntimeError('Prefixo diferente de /usr/local.')


def repo_tap():
    owner, repository = repo().split('/')
    if not repository.startswith('homebrew-'):
        raise RuntimeError('O repositório precisa chamar-se homebrew-intel (ou homebrew-<tap>).')
    return owner, repository, owner + '/' + repository.removeprefix('homebrew-')


def read_roots():
    roots = []
    for line in (ROOT / 'packages.txt').read_text().splitlines():
        name = line.split('#', 1)[0].strip()
        if not name:
            continue
        # Fórmulas de taps de terceiros entram como owner/tap/nome; nome curto é core.
        if '/' in name and (name.count('/') != 2 or
                            not all(re.fullmatch(r'[a-z0-9][a-z0-9+_.@-]*', seg)
                                    for seg in name.split('/'))):
            raise RuntimeError('Nome inválido: ' + name)
        roots.append(canonical(name) if '/' not in name else name)
    if not roots:
        raise RuntimeError('packages.txt vazio.')
    return roots


def tap_source_taps(external_taps):
    taps_map = {}
    taps_path = ROOT / 'taps.txt'
    if taps_path.exists():
        for line in taps_path.read_text().splitlines():
            entry = line.split('#', 1)[0].strip()
            if entry:
                tap_name, _, remote = entry.partition(' ')
                taps_map[tap_name] = remote.strip()
    for external in sorted(external_taps):
        try:
            retry('brew', 'tap', external,
                  *([taps_map[external]] if taps_map.get(external) else []))
        except subprocess.CalledProcessError:
            # Tap indisponível (rede): as fórmulas dele caem no fallback de
            # origem indisponível (frozen/skip) em vez de derrubar o plan.
            print(f'Tap indisponível; seguindo sem ele: {external}', flush=True)
            continue
        # Sem confiança o brew recusa carregar as fórmulas do tap de origem.
        try:
            retry('brew', 'trust', external)
        except subprocess.CalledProcessError:
            print(f'Trust falhou para {external}; seguindo', flush=True)


def tap_path_of(owner, repository):
    return (Path(run('brew', '--repository', capture=True).strip())
            / 'Library/Taps' / owner / repository)


def tap_backup_path(tap_path):
    # Ponto inicial: o brew varre Library/Taps/*/* e listaria o backup como um
    # tap extra (italoag/intel.orig), que ele tentaria atualizar e confiar.
    return tap_path.with_name('.' + tap_path.name + '.orig')


def link_own_tap(owner, repository, tap):
    # Disponibiliza o checkout como tap local sem clonar uma versão antiga.
    global _tap_backup
    tap_path = tap_path_of(owner, repository)
    tap_path.parent.mkdir(parents=True, exist_ok=True)
    if tap_path.is_dir() and not tap_path.is_symlink():
        # Clone de verdade (máquina do usuário): guarda ao lado e devolve no
        # fim. Deixar o tap apontando para .work quebra o brew assim que o
        # diretório de trabalho é limpo — e .work é descartado a cada run.
        backup = tap_backup_path(tap_path)
        if backup.is_symlink():
            backup.unlink()
        elif backup.exists():
            shutil.rmtree(backup)
        tap_path.rename(backup)
        _tap_backup = (backup, tap_path)
        atexit.register(restore_tap)
    if tap_path.is_symlink():
        tap_path.unlink()
    elif tap_path.exists():
        shutil.rmtree(tap_path)
    tap_path.symlink_to(TAP_ROOT, target_is_directory=True)
    # Brew recusa carregar fórmulas de taps não confiáveis ao resolver dependências.
    run('brew', 'trust', tap)


def recover_tap(owner, repository):
    # Run interrompida deixa o tap apontando para .work/tap-local — que a
    # próxima run apaga — e o clone real guardado: devolve o clone antes de
    # qualquer coisa, senão o brew fica com um tap pendurado.
    global _tap_backup
    tap_path = tap_path_of(owner, repository)
    for backup in (tap_backup_path(tap_path),
                   tap_path.with_name(tap_path.name + '.orig')):
        if backup.is_dir() and not backup.is_symlink():
            _tap_backup = (backup, tap_path)
            restore_tap()
            return


def restore_tap():
    # Devolve o clone do usuário para o lugar do symlink. Idempotente: roda no
    # fim do build e de novo no atexit, cobrindo erro e interrupção.
    global _tap_backup
    if _tap_backup is None:
        return
    (backup, tap_path), _tap_backup = _tap_backup, None
    if tap_path.is_symlink():
        tap_path.unlink()
    elif tap_path.exists():
        shutil.rmtree(tap_path)
    if backup.exists():
        backup.rename(tap_path)
        print(f'Tap restaurado: {tap_path}', flush=True)


def build_graph(roots, external_taps):
    graph, sources, reusable = {}, {}, {}
    aux = {'aliases': {}, 'renames': {}, 'frozen': [], 'skipped': [],
           'runtime_graph': {}, 'test_graph': {}}
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in graph:
            continue
        full_ref = name if '/' in name else 'homebrew/core/' + name
        local_rb = TAP_ROOT / 'Formula' / (short_name(name) + '.rb')
        try:
            info = formula_info(full_ref)
        except subprocess.CalledProcessError:
            # Tap de origem sumiu (formula removida upstream): um membro já
            # publicado segue no plano a partir do .rb local com o fp do
            # manifesto; um nunca publicado sai do plano. Um tap morto não
            # pode derrubar o plan inteiro.
            if local_rb.exists():
                print(f'Fórmula indisponível na origem; mantendo a publicada: {name}',
                      flush=True)
                graph[name] = []
                sources[name] = local_rb.read_text()
                reusable[name] = True
                aux['frozen'].append(name)
            else:
                print(f'Fórmula indisponível na origem; fora do plano: {name}',
                      flush=True)
                aux['skipped'].append(name)
            continue
        if info['full_name'].removeprefix('homebrew/core/') != name:
            raise RuntimeError('Use nome canônico em vez de alias: ' + name)
        subs = dep_substitutions()
        discovered, runtime, test_only = [], [], []
        for raw in deps(full_ref, annotate=True):
            dep, tags = split_annotated_dep(raw)
            resolved = canonical(substitute_dep(dep, subs), external_taps)
            discovered.append(resolved)
            # --direct garante que a anotação é da relação com ESTA fórmula,
            # não de uma toolchain transitiva. rust/python/cmake ficam fora do
            # fingerprint quando são só build; ferramentas invocadas pelo test
            # ficam fora do fp, mas entram no fechamento de validação.
            if not tags & {'build', 'test'}:
                runtime.append(resolved)
            if 'test' in tags:
                test_only.append(resolved)
        injected = [canonical(dep, external_taps) for dep in extra_deps(name)]
        graph[name] = list(dict.fromkeys(discovered + injected))
        aux['runtime_graph'][name] = list(dict.fromkeys(runtime + injected))
        aux['test_graph'][name] = list(dict.fromkeys(test_only))
        sources[name] = run('brew', 'cat', '--formula', full_ref, capture=True)
        # arm64-only upstream (openjdk 27 largou Intel): o install recusa no
        # runner x86_64; o info JSON nem expõe o requisito, só a fonte.
        if re.search(r'depends_on\s+arch:\s*:arm64', sources[name]):
            aux.setdefault('arch_skipped', []).append(name)
        files = ((info.get('bottle') or {}).get('stable') or {}).get('files') or {}
        # Bottle Intel reutilizável: qualquer tag macOS x86_64 que o brew despeja.
        reusable[name] = any('arm64' not in tag and 'aarch64' not in tag
                             and 'linux' not in tag for tag in files)
        # Aliases/renames vivem no tap de origem (Aliases/*, formula_renames.json)
        # e precisam ser copiados: o brew só cria opt/<alias> se o tap da
        # fórmula declarar o alias (ex.: depends_on "pkg-config" -> pkgconf).
        aux['aliases'][name] = [a.split('/')[-1] for a in info.get('aliases') or []]
        aux['renames'][name] = [o.split('/')[-1] for o in info.get('oldnames') or []]
        # disabled é irrecuperável (brew recusa o install); deprecated só avisa.
        aux.setdefault('disabled', []).extend(
            [name] if info.get('disabled') else [])
        aux.setdefault('deprecated', []).extend(
            [name] if info.get('deprecated') else [])
        pending.extend(graph[name])
    return graph, sources, reusable, aux


def owners(order):
    file_owner = {}
    for name in order:
        owner = file_owner.get(short_name(name))
        if owner is None or ('/' in owner and '/' not in name):
            file_owner[short_name(name)] = name
    # Mesma fórmula oferecida por core e por tap externa: o core vence, pois deps
    # de nome curto sempre resolvem para homebrew/core. Duas taps externas com o
    # mesmo nome curto continuam ambíguas e abortam.
    ambiguous = [name for name in order
                 if file_owner[short_name(name)] != name
                 and '/' in file_owner[short_name(name)]]
    if ambiguous:
        raise RuntimeError('Colisão de nomes entre taps externas: ' + ', '.join(ambiguous))
    dropped = {name for name in order
               if '/' in name and file_owner[short_name(name)] != name}
    for name in sorted(dropped):
        print(f'Colisão resolvida por homebrew/core: {name} usa '
              f'{file_owner[short_name(name)]}', flush=True)
    return file_owner, dropped


def fingerprint_graph(order, graph, file_owner, ignore_build_tools=True):
    # Subgrafo de donos: uma dep descartada resolve para o dono core, que pode
    # aparecer depois em order. Ferramentas clássicas de build ficam de fora:
    # entram no grafo de quase tudo e um bump de patch do pkgconf invalidava
    # 160 fórmulas — inclusive o llvm, que não cabe no orçamento de 6h.
    owner_names = [name for name in order if file_owner[short_name(name)] == name]
    ograph = {name: {file_owner[short_name(dep)] for dep in graph.get(name, [])
                     if file_owner[short_name(dep)] != name}
              for name in owner_names}
    if ignore_build_tools:
        ograph = {name: {dep for dep in deps if short_name(dep) not in BUILD_TOOLS}
                  for name, deps in ograph.items()}
    return owner_names, ograph


def member_fp_digest(source, dep_fps, patch_shas, name):
    # Sem o termo quando não há patch: preserva o fp de quem já publicou.
    payload = source + json.dumps(sorted(dep_fps)) + (
        json.dumps(patch_shas[name], sort_keys=True) if name in patch_shas else '')
    return hashlib.sha256(payload.encode()).hexdigest()


def member_fps(order, graph, sources, file_owner, patch_shas=None,
               ignore_build_tools=True, runtime_graph=None):
    # Fingerprint por fórmula: fonte UPSTREAM (invariante a mudanças de
    # normalização nossas) + patches embutidos + fingerprint das deps de
    # RUNTIME, para que mudança de ABI/biblioteca invalide dependentes em
    # cascata. Deps exclusivas de build/test (rust/python/go gerando ou
    # compilando o binário) ficam fora: o artefato instalado não linka nelas e
    # continua validado por brew test/linkage. O grafo completo segue mandando
    # no particionamento e na instalação; aqui ele é só o fallback legado.
    patch_shas = patch_shas or {}
    cascade = graph if runtime_graph is None else runtime_graph
    owner_names, ograph = fingerprint_graph(
        order, cascade, file_owner, ignore_build_tools)
    fps = {}
    for name in topo(owner_names, ograph):
        fps[name] = member_fp_digest(
            sources[name], [fps[dep] for dep in ograph[name]], patch_shas, name)
    for name in order:
        if file_owner[short_name(name)] != name:
            fps[name] = fps[file_owner[short_name(name)]]
    return fps


def legacy_fp_variants(order, graph, sources, legacy_norm, normalized,
                       file_owner, patch_shas):
    # Formatos de fingerprint que já publicaram checkpoints. O primeiro é o
    # predecessor imediato do fp runtime-aware; os outros cobrem migrações
    # anteriores do pipeline (fonte normalizada e/ou build tools incluídas).
    specs = [
        ('upstream-all-deps', sources, patch_shas, True),
        ('normalized-legacy', legacy_norm, {}, True),
        ('normalized-with-build-tools', normalized, patch_shas, False),
    ]
    variants = []
    for label, source_map, patches, ignore_tools in specs:
        owner_names, ograph = fingerprint_graph(
            order, graph, file_owner, ignore_tools)
        variants.append({
            'label': label,
            'sources': source_map,
            'patches': patches,
            'ignore_tools': ignore_tools,
            'owner_names': owner_names,
            'ograph': ograph,
            'fps': member_fps(order, graph, source_map, file_owner, patches,
                              ignore_build_tools=ignore_tools),
        })
    return variants


def reconstructs_legacy_fp(name, target, variant, known_fps, safe_fps,
                           runtime_deps, max_attempts=2000):
    # Prova conservadora: o hash só confere se a fonte/patches atuais e uma
    # combinação de fps de deps publicadas forem exatamente os usados no bottle.
    # Build deps podem estar velhas sem problema; deps de runtime são filtradas
    # depois pela validade em cascata. Busca best-first prioriza fps atuais e
    # fps já comprovados; falhar a busca só causa rebuild, nunca falso positivo.
    deps = sorted(variant['ograph'][name])
    choices, penalties = [], []
    for dep in deps:
        values = known_fps.get(dep) or []
        if dep in runtime_deps:
            # Não basta a dep ter algum checkpoint válido em outro fragmento:
            # o hash do dependente precisa ter sido calculado exatamente com um
            # desses checkpoints. Um valor antigo da mesma dep representa outra
            # ABI e não pode certificar o artefato.
            values = [fp_value for fp_value in values
                      if fp_value in safe_fps.get(dep, ())]
        if not values:
            return False
        def priority(fp_value):
            if fp_value == variant['fps'].get(dep):
                rank = 0
            elif fp_value in safe_fps.get(dep, ()):  # runtime-validado
                rank = 1
            else:
                rank = 2
            return rank
        ranked = sorted(dict.fromkeys(values),
                        key=lambda fp_value: (priority(fp_value), fp_value))[:6]
        choices.append(ranked)
        penalties.append([priority(fp_value) for fp_value in ranked])
    def digest(indices):
        dep_fps = [choices[i][indices[i]] for i in range(len(deps))]
        return member_fp_digest(variant['sources'][name], dep_fps,
                                variant['patches'], name)
    if not deps:
        return digest(()) == target
    start = (0,) * len(deps)
    heap = [(0, start)]
    seen, attempts = set(), 0
    while heap and attempts < max_attempts:
        _, indices = heapq.heappop(heap)
        if indices in seen:
            continue
        seen.add(indices)
        attempts += 1
        if digest(indices) == target:
            return True
        for pos in range(len(deps)):
            if indices[pos] + 1 >= len(choices[pos]):
                continue
            nxt = list(indices)
            nxt[pos] += 1
            nxt = tuple(nxt)
            if nxt not in seen:
                penalty = sum(penalties[i][nxt[i]] for i in range(len(deps)))
                heapq.heappush(heap, (penalty, nxt))
    return False


def migration_safe_fps(order, graph, runtime_graph, sources, legacy_norm,
                       normalized, file_owner, patch_shas, fps, tables):
    # fingerprints antigos que podem ser reendereçados para o fp runtime-aware
    # sem rebuild. Um fp é seguro quando (a) ainda confere no formato legado
    # atual ou (b) reconstruímos o hash publicado a partir dos checkpoints das
    # deps — e todas as deps de runtime já foram comprovadas válidas. O critério
    # é intencionalmente incompleto: falso negativo só reconstrói; falso
    # positivo certificaria ABI errada, então é inaceitável.
    variants = legacy_fp_variants(order, graph, sources, legacy_norm, normalized,
                                  file_owner, patch_shas)
    owner_names, runtime_ograph = fingerprint_graph(
        order, runtime_graph, file_owner, True)
    owner_by_short = {short_name(name): name for name in owner_names}
    known_fps = {name: [] for name in owner_names}
    for _, table in tables:
        for short, entry in table.items():
            owner = owner_by_short.get(short)
            fp_value = (entry or {}).get('fp') if isinstance(entry, dict) else None
            if owner and fp_value and fp_value not in known_fps[owner]:
                known_fps[owner].append(fp_value)
    safe_fps, runtime_valid = {}, {}
    for name in topo(owner_names, runtime_ograph):
        published = known_fps.get(name, [])
        safe = set()
        # O fp novo já estar publicado também comprova a entrada; não migra,
        # mas permite que dependentes migrem em cascata.
        exact_current = fps[name] in published
        for variant in variants:
            current = variant['fps'][name]
            safe.update(fp_value for fp_value in published if fp_value == current)
        for fp_value in published:
            if fp_value in safe or fp_value == fps[name]:
                continue
            runtime_deps_ok = all(runtime_valid.get(dep, False)
                                  for dep in runtime_ograph[name])
            if not runtime_deps_ok:
                continue
            if any(reconstructs_legacy_fp(name, fp_value, variant,
                                          known_fps, safe_fps,
                                          runtime_ograph[name])
                   for variant in variants):
                safe.add(fp_value)
        safe_fps[name] = safe
        runtime_valid[name] = exact_current or bool(safe)
    return safe_fps


def graft_bottle_block(normalized, promoted):
    # Recria o .rb promovido no formato atual: fonte normalizada nova (deps
    # qualificadas) + o bloco bottle do asset publicado (root_url/sha256). Sem
    # isso, .rb antigos com deps curtas persistiriam no release e no repo até
    # o membro republicar.
    match = re.search(r'(?ms)^  bottle do\n.*?^  end\n', promoted)
    if not match:
        return normalized
    block = match.group(0)
    if re.search(r'(?ms)^  bottle do\n', normalized):
        return re.sub(r'(?ms)^  bottle do\n.*?^  end\n', block,
                      normalized, count=1)
    idx = normalized.rfind('\nend')
    if idx == -1:
        return normalized
    return normalized[:idx + 1] + block + '\n' + normalized[idx + 1:]


def write_aux_files(aliases, renames):
    # Alias vira symlink Aliases/<alias> -> ../Formula/<alvo>.rb (formato do
    # homebrew-core); renames vira formula_renames.json na raiz do tap.
    aliases_dir = TAP_ROOT / 'Aliases'
    for stale in aliases_dir.iterdir() if aliases_dir.is_dir() else []:
        if stale.name not in aliases:
            stale.unlink()
    for alias, target in aliases.items():
        link = aliases_dir / alias
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to('../Formula/' + target + '.rb')
    renames_path = TAP_ROOT / 'formula_renames.json'
    if renames:
        renames_path.write_text(json.dumps(renames, indent=2, sort_keys=True) + '\n')
    elif renames_path.exists():
        renames_path.unlink()


def add_local_patches(normalized, tap):
    # Patches/<short>/*.diff que a fórmula não referencia entram como patch
    # block no tap gerado: correções nossas para quebras do SDK 26 (ex.: folly
    # compilando com -mno-sse2) sem editar o upstream.
    for name, source in normalized.items():
        patch_dir = ROOT / 'Patches' / short_name(name)
        for dep in extra_deps(name):
            line = f'  depends_on "{tap}/{dep}"\n'
            if line in source:
                continue
            matches = list(re.finditer(r'(?m)^  depends_on [^\n]+\n', source))
            if matches:
                idx = matches[-1].end()
                source = source[:idx] + line + source[idx:]
            else:
                head, sep, tail = source.rpartition('\nend\n')
                if sep:
                    source = head + '\n' + line + 'end\n' + tail
        if not patch_dir.is_dir():
            normalized[name] = source
            continue
        for patch_file in sorted(patch_dir.glob('*.diff')):
            rel = patch_file.relative_to(ROOT).as_posix()
            if f'"{rel}"' in source:
                continue
            head, sep, tail = source.rpartition('\nend\n')
            if not sep:
                continue
            source = (head + f'\n  patch do\n    file "{rel}"\n  end\n'
                      + 'end\n' + tail)
        normalized[name] = source
    return normalized


def collect_patches(order, normalized, file_owner):
    # patch do file "Patches/..." end referencia arquivos da raiz do tap de
    # origem (ex.: python@3.14 -> Patches/python/3.13-sysconfig.diff). brew cat
    # traz só o .rb; copia os arquivos para o tap gerado no mesmo caminho.
    patches, patch_shas = {}, {}
    tap_dirs = {}
    for name in order:
        if file_owner[short_name(name)] != name:
            continue
        refs = re.findall(r'(?m)^\s*file\s+"([^"]+)"', normalized[name])
        for rel in refs:
            origin = 'homebrew/core' if '/' not in name else name.rsplit('/', 1)[0]
            if origin not in tap_dirs:
                tap_dirs[origin] = Path(
                    run('brew', '--repository', origin, capture=True).strip())
            src = tap_dirs[origin] / rel
            if not src.is_file():
                # Patch nosso (Patches/ do repo): a origem não o tem.
                src = TAP_ROOT / rel
            if not src.is_file():
                raise RuntimeError(f'Patch referenciado ausente em {origin}: {rel}')
            patches[rel] = src.read_text()
            patch_shas.setdefault(name, {})[rel] = hashlib.sha256(
                patches[rel].encode()).hexdigest()
    return patches, patch_shas


def partition(order, graph, build_set, nshards):
    # Afinidade por PESO de dependências compartilhadas: uma dep cara num
    # shard (llvm=40) deve puxar seus dependentes para o mesmo shard, senão
    # o dependente compila a dep localmente — llvm duplicado desperdiça
    # horas de runner. O desconto é o peso real da dep (capado em 40): vale
    # pagar um cluster pesado para não duplicar uma compilação inteira. Deps
    # leves compartilhadas quase não movem, então o balanceamento segue
    # dominando fora das cadeias caras.
    def weight(name):
        return member_weight(name, graph, build_set)
    heavy_of = heavy_ancestors(order, graph)
    owner_shard = {}
    shards = [[] for _ in range(nshards)]
    cost = [0] * nshards
    for name in order:
        # Afinidade considera a dep direta e também os ancestrais pesados
        # transitivos: sem isso a cadeia fish -> libssh2 -> llvm se espalha e
        # cada shard acaba compilando (ou adiando) o llvm por conta própria.
        deps = set(graph[name]) | heavy_of[name]
        best = min(range(nshards), key=lambda i: cost[i] - sum(
            min(weight(dep), 40)
            for dep in deps if owner_shard.get(dep) == i))
        owner_shard[name] = best
        shards[best].append(name)
        cost[best] += weight(name)
    return shards


def verify_poured(full, name):
    tab = formula_info(full)['installed']
    if not tab or not all(item.get('poured_from_bottle') for item in tab):
        raise RuntimeError('Instalação recompilou em vez de usar bottle: ' + name)


def verify_closure(order, file_owner, dropped, graph, tap):
    for name in order:
        if name in dropped or file_owner[short_name(name)] != name:
            continue
        full = tap + '/' + short_name(name)
        # Deps implícitas por extensão/VCS (ex.: url .7z -> p7zip) não têm texto
        # para reescrever: o brew as resolve pelo nome curto, e o keg do tap
        # instalado antes na ordem do grafo satisfaz a exigência.
        outside = [dep for dep in deps(full)
                   if not dep.startswith(tap + '/')
                   and dep.removeprefix('homebrew/core/') not in graph]
        if outside:
            raise RuntimeError(f'Dependências sem redirecionamento em {full}: {outside}')


def plan():
    checks()
    clean_ci_runner()
    owner, repository, tap = repo_tap()
    WORK.mkdir(exist_ok=True)
    # Atualiza explicitamente; nas etapas seguintes as versões ficam congeladas.
    brew_update()
    retry('brew', 'tap', '--force', 'homebrew/core')
    core = Path(run('brew', '--repository', 'homebrew/core', capture=True).strip())
    core_commit = run('git', 'rev-parse', 'HEAD', cwd=core, capture=True).strip()
    licenses = [p for p in (core / 'LICENSE.txt', core / 'LICENSE') if p.is_file()]
    if not licenses:
        raise RuntimeError('Licença de homebrew/core não encontrada; importação interrompida.')
    roots = read_roots()
    external_taps = {name.rsplit('/', 1)[0] for name in roots if '/' in name}
    tap_source_taps(external_taps)
    graph, sources, reusable, aux = build_graph(roots, external_taps)
    skipped = set(aux.get('skipped') or [])
    # Desabilitada upstream: brew recusa o install, então congelamos a versão
    # já publicada (o tap existe para preservar bottles que o upstream largou);
    # sem publicação anterior não há o que preservar e o membro sai do plano.
    for reason, names in (('desabilitada', aux.get('disabled')),
                          ('só arm64', aux.get('arch_skipped'))):
        for name in sorted(set(names or [])):
            local_rb = TAP_ROOT / 'Formula' / (short_name(name) + '.rb')
            if local_rb.exists():
                print(f'Fórmula {reason} upstream; mantendo a publicada: {name}',
                      flush=True)
                aux['frozen'].append(name)
                sources[name] = local_rb.read_text()
                reusable[name] = True
            else:
                print(f'Fórmula {reason} upstream; fora do plano: {name}',
                      flush=True)
                skipped.add(name)
    runtime_graph = aux.get('runtime_graph') or {}
    test_graph = aux.get('test_graph') or {}
    if skipped:
        roots = [r for r in roots if r not in skipped]
        graph = {n: [d for d in ds if d not in skipped]
                 for n, ds in graph.items() if n not in skipped}
        runtime_graph = {n: [d for d in ds if d not in skipped]
                         for n, ds in runtime_graph.items() if n not in skipped}
        test_graph = {n: [d for d in ds if d not in skipped]
                      for n, ds in test_graph.items() if n not in skipped}
    if aux.get('deprecated'):
        print('Aviso: deprecated upstream: ' + ', '.join(sorted(aux['deprecated'])),
              flush=True)
    order = topo(roots, graph)
    file_owner, dropped = owners(order)
    alias_map, renames, lookup = {}, {}, {}
    for name in order:
        if file_owner[short_name(name)] != name:
            continue
        short = short_name(name)
        for alias in aux['aliases'].get(name, []):
            previous = alias_map.setdefault(alias, short)
            if previous != short:
                raise RuntimeError(
                    f'Alias {alias} reivindicado por {previous} e {short}')
            lookup[alias] = name
        for old in aux['renames'].get(name, []):
            previous = renames.setdefault(old, short)
            if previous != short:
                raise RuntimeError(
                    f'Rename {old} reivindicado por {previous} e {short}')
            lookup[old] = name
    # Fórmula arm64-only fora do plano: dependentes usam a variante Intel mais
    # recente (openjdk -> openjdk@25); sem isso gradle/ghidra nunca instalam.
    for name in sorted(set(aux.get('arch_skipped') or []) & skipped):
        base = short_name(name)
        siblings = sorted(n for n in graph if short_name(n).startswith(base + '@'))
        if siblings:
            lookup[base] = short_name(siblings[-1])
            print(f'Dependentes de {base} usam {lookup[base]} (Intel)', flush=True)
    # Ignora alterações exclusivamente nos bottles upstream. lookup redireciona
    # deps declaradas por alias/nome antigo (depends_on "pkg-config" -> pkgconf)
    # para o membro canônico, ou resolveriam no alias do core.
    normalized = add_local_patches(
        {name: transform(src, tap, set(graph), reusable[name], lookup)
         for name, src in sources.items()}, tap)
    write_aux_files(alias_map, renames)
    patches, patch_shas = collect_patches(order, normalized, file_owner)
    for rel, content in patches.items():
        dest = TAP_ROOT / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content)
    release = release_for_tag(create=True)
    # Principal + fragmentos: os fragmentos são o checkpoint de cada shard e
    # valem mesmo quando um publish falha em consolidar — só o manifesto
    # principal deixaria membros publicados como pendentes e os rebuildaria.
    fps = member_fps(order, graph, sources, file_owner, patch_shas,
                     runtime_graph=runtime_graph)
    manifest = combined_manifest(release, fps=fps)
    # Membro congelado (origem sumiu): fp do manifesto preserva o bottle já
    # publicado; recalcular sobre o .rb local invalidaria e tentaria rebuild.
    for name in aux.get('frozen') or []:
        entry = manifest.get(short_name(name)) or {}
        if entry.get('fp'):
            fps[name] = entry['fp']
    if manifest:
        # Migração de fingerprint: se a fonte upstream e as deps de um membro
        # publicado não mudaram (fp legado confere), só atualiza o fp —
        # o bottle já publicado continua válido e não precisa rebuild.
        legacy_norm = {n: transform(s, tap, set(graph), reusable[n])
                       for n, s in sources.items()}
        tables = [('manifest.json', manifest)]
        release_asset_list = release_assets(release['id'])
        for asset in release_asset_list:
            if re.fullmatch(r'manifest-(?:\d+|local)\.json', asset['name']):
                fetched = fetch_if_present(asset['browser_download_url'])
                if fetched:
                    tables.append((asset['name'], json.loads(fetched)))
        migration_safe = migration_safe_fps(
            order, graph, runtime_graph, sources, legacy_norm, normalized,
            file_owner, patch_shas, fps, tables)
        migrated = 0
        for asset_name, table in tables:
            dirty = False
            for name in order:
                short = short_name(name)
                entry = table.get(short)
                if not entry or entry.get('fp') == fps[name]:
                    continue
                # Só migra por formato de fp legado. Um atalho anterior
                # migrava também quando o NOME do asset batia com a versão
                # da fórmula — mas isso certificava como válido qualquer
                # bottle cuja versão própria não mudou, mesmo com o fechamento
                # de deps alterado: foi assim que python@3.14 (libintl.8),
                # merve (libsimdutf.38) e edencommon (símbolo de folly
                # removido) ficaram eternamente "publicados" com ABI quebrada.
                # Mudança real de dep exige rebuild real; migração por versão
                # escondia isso e o rebuild.txt virava remendo permanente.
                if entry['fp'] in migration_safe.get(name, ()):
                    table[short] = {**entry, 'fp': fps[name]}
                    migrated += 1
                    dirty = True
            if dirty:
                path = WORK / asset_name
                path.write_text(json.dumps(table, indent=2))
                upload_asset(release['id'], path, asset_name)
        if migrated:
            print(f'{migrated} checkpoints migrados para o novo fingerprint',
                  flush=True)
            # O merge inicial foi feito antes da migração e pode ter escolhido
            # um fragmento antigo (o node 26.13 sombreava o 26.15). Recalcula
            # já com os checkpoints reendereçados para o fp runtime-aware.
            manifest = combined_manifest(release, fps=fps)
    assets = {asset['name'] for asset in release_assets(release['id'])}
    build_set = set()
    for name in order:
        if file_owner[short_name(name)] != name:
            continue  # membro descartado por colisão acompanha o dono do arquivo.
        entry = manifest.get(short_name(name)) or {}
        if entry.get('fp') != fps[name]:
            build_set.add(name)
        elif not reusable[name] and entry.get('asset') not in assets:
            build_set.add(name)  # fingerprint ok mas asset sumiu do release.
        elif not reusable[name] and entry.get('asset'):
            # Manifesto diz publicado, mas o .rb promovido está sem bloco
            # bottle (o publish removeu um bloco que julgou órfão). Dep sem
            # bottle derruba todo --build-bottle que depende dela, então o
            # membro volta para a fila e recupera o bloco.
            promoted = TAP_ROOT / 'Formula' / (short_name(name) + '.rb')
            if promoted.is_file() and 'bottle do' not in promoted.read_text():
                build_set.add(name)
    # rebuild.txt: membros que precisam de rebuild por um motivo que o
    # fingerprint não enxerga — bottle construído contra uma dep que mudou de
    # soname (python@3.14 x libintl.8 do gettext), por exemplo. Uma linha por
    # nome curto; o membro volta para a fila e é republicado.
    force = ROOT / 'rebuild.txt'
    if force.is_file():
        pedidos = {line.split('#', 1)[0].strip()
                   for line in force.read_text().splitlines()} - {''}
        for name in order:
            short = short_name(name)
            if short in pedidos and file_owner[short] == name:
                if name not in build_set:
                    print(f'Rebuild forçado por rebuild.txt: {short}', flush=True)
                build_set.add(name)
    shards = prioritize(partition(order, graph, build_set, SHARDS),
                        graph, build_set)
    # A verificação de escape roda no plan: falha antes de gastar minutos de shard.
    formula_dir = TAP_ROOT / 'Formula'
    if formula_dir.exists():
        shutil.rmtree(formula_dir)
    formula_dir.mkdir()
    for name in order:
        if file_owner[short_name(name)] == name:
            (formula_dir / (short_name(name) + '.rb')).write_text(normalized[name])
    link_own_tap(owner, repository, tap)
    # Avalia toda fórmula gerada e valida symlinks de alias: DSL/sintaxe
    # quebrada falha aqui, antes de gastar minutos de shard.
    run('brew', 'readall', '--os=tahoe', '--arch=intel', '--aliases', tap)
    verify_closure(order, file_owner, dropped, graph, tap)
    plan_data = {'tap': tap, 'order': order, 'graph': graph, 'roots': roots,
                 'runtime_graph': runtime_graph, 'test_graph': test_graph,
                 'normalized': normalized, 'reusable': reusable, 'fps': fps,
                 'build_set': sorted(build_set), 'shards': shards,
                 'file_owner': file_owner, 'dropped': sorted(dropped),
                 'patches': patches, 'aliases': alias_map, 'renames': renames,
                 'core_commit': core_commit}
    plan_path = WORK / 'plan.json'
    plan_path.write_text(json.dumps(plan_data))
    upload_asset(release['id'], plan_path, 'plan.json')
    total = len(order)
    print(f'Snapshot: {total} fórmulas; {len(build_set)} precisam de build; '
          f'{sum(1 for n in order if reusable.get(n))} reutilizadas; '
          f'{len(dropped)} colisões resolvidas por core.', flush=True)
    for i, members in enumerate(shards):
        todo = [n for n in members if n in build_set]
        print(f'Shard {i}: {len(members)} membros ({len(todo)} builds): '
              + ', '.join(todo)[:200], flush=True)
    if not build_set:
        print('Nada a construir; shards desnecessários.', flush=True)
        output_lines = ['has_work=false', 'shard_ids=[]']
    else:
        output_lines = ['has_work=true',
                        'shard_ids=' + json.dumps([i for i, s in enumerate(shards) if s])]
    output_file = os.environ.get('GITHUB_OUTPUT')
    if output_file:
        with open(output_file, 'a') as stream:
            stream.write('\n'.join(output_lines) + '\n')


def load_plan():
    release = release_for_tag()
    for asset in release_assets(release['id']):
        if asset['name'] == 'plan.json':
            return release, json.loads(download(asset['browser_download_url']))
    raise RuntimeError('plan.json ausente no release; execute o job plan primeiro.')


def apply_local_formula_overrides():
    # .work/formula-overrides/<short>.rb substitui a fórmula do plano somente
    # no builder local. Serve para toolchain de build já instalada (rust/llvm)
    # quando ela é build-only do alvo: o fingerprint runtime do bottle não a
    # carrega, mas o brew --build-bottle exigiria a versão mais nova mesmo assim.
    # Não vale no CI: overrides são uma decisão explícita da máquina que valida
    # o artefato com postinstall/test/linkage antes de publicar.
    override_dir = WORK / 'formula-overrides'
    if not override_dir.is_dir():
        return
    formula_dir = TAP_ROOT / 'Formula'
    for source in sorted(override_dir.glob('*.rb')):
        target = formula_dir / source.name
        target.write_text(source.read_text())
        print('Override local de fórmula:', source.stem, flush=True)


def write_formula_dir(plan_data):
    formula_dir = TAP_ROOT / 'Formula'
    formula_dir.mkdir(exist_ok=True)
    keep = {short_name(name) for name in plan_data['order']
            if plan_data['file_owner'][short_name(name)] == name}
    for stale in formula_dir.glob('*.rb'):
        if stale.stem not in keep:
            stale.unlink()
    # Patch files e aliases vivem no plan (o checkout do shard é novo).
    for rel, content in (plan_data.get('patches') or {}).items():
        dest = TAP_ROOT / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content)
    write_aux_files(plan_data.get('aliases') or {}, plan_data.get('renames') or {})
    normalized = plan_data['normalized']
    build_set = set(plan_data['build_set'])
    for name in plan_data['order']:
        if plan_data['file_owner'][short_name(name)] != name:
            continue
        target = formula_dir / (short_name(name) + '.rb')
        # Membros fora do build_set mantêm o arquivo promovido com o bottle
        # publicado; membros do build_set recebem a fonte normalizada (sem bottle
        # ou com o bloco upstream preservado quando reutilizado).
        if name in build_set or not target.exists():
            target.write_text(normalized[name])


def repair_bottle_urls(text, asset_names):
    # Assets publicados com basename codificado foram gravados pelo GitHub com %
    # sanitizado para . (openssl%403 -> openssl.403) e a URL do .rb dá 404:
    # reescreve para o nome efetivamente gravado quando ele existe no release.
    pattern = re.compile(r'(url "https://[^"]*/)([^"?]+)(")')
    def repair(match):
        raw = match.group(2)
        if urllib.parse.unquote(raw) in asset_names or raw in asset_names:
            return match.group(0)
        fixed = re.sub(r'[^\w.\-]', '.', raw)
        if fixed in asset_names:
            return match.group(1) + urllib.parse.quote(fixed) + match.group(3)
        return match.group(0)
    return pattern.sub(repair, text)


def adopt_bottles(release, full, formula_dir, fps=None):
    # Dependência de outro shard: se o dono já publicou, adota o arquivo com o
    # bloco bottle e o brew despeja em vez de compilar a dep duplicada. Só
    # adota quando o asset existe de verdade (manifesto reconsultado a cada
    # chamada): um Formula-*.rb promovido pode apontar para um bottle ainda
    # não publicado pelo dono — adotar sem checar vira 404 na hora do install.
    assets = release_assets(release['id'])
    asset_map = {asset['name']: asset['browser_download_url'] for asset in assets}
    manifest = combined_manifest(release, assets, fps=fps)
    fp_by_short = {short_name(name): fp for name, fp in (fps or {}).items()}
    for dep in run('brew', 'deps', '--formula', '--full-name', '--include-build',
                   '--include-test', full, capture=True).split():
        dep_short = dep.split('/')[-1]
        asset_name = f'Formula-{dep_short}.rb'
        if asset_name not in asset_map:
            continue
        entry = manifest.get(dep_short) or {}
        target = formula_dir / (dep_short + '.rb')
        current = target.read_text() if target.exists() else ''
        if not published_bottle_matches_formula(
                dep_short, entry, asset_map, current, fp_by_short.get(dep_short)):
            if entry.get('asset') in asset_map:
                print('Ignorando bottle de versão anterior:', dep_short, flush=True)
            continue
        fetched = fetch_if_present(asset_map[asset_name])
        if fetched is None:
            continue
        fetched = repair_bottle_urls(fetched.decode(), asset_map)
        if 'bottle do' not in fetched:
            print('Ignorando .rb publicado sem bloco bottle:', dep_short,
                  flush=True)
            continue
        # Manifesto e .rb vêm de runs diferentes: o arquivo pode ter o bloco
        # bottle de outra versão. Adotá-lo dá 404 no install e o shard compila
        # a dep da fonte em vez de despejar o bottle do dono.
        if bottle_block_missing(fetched, dep_short, asset_map):
            print('Ignorando .rb com bottle ausente no release:', dep_short,
                  flush=True)
            continue
        if not target.exists() or target.read_text() != fetched:
            print('Adotando bottle publicado por outro shard:', dep_short, flush=True)
            target.write_text(fetched)


def keg_installed(short):
    return subprocess.run(['brew', 'list', '--formula', '--versions', short],
                          cwd=ROOT, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def stable_version_installed(full):
    # Keg de versão antiga não pode mascarar falha de build: o retry de link
    # só vale quando a versão da fórmula está de fato instalada. O keg grava
    # versão e revisão juntas (texinfo 7.3 com revision 1 -> "7.3_1"), então
    # comparar só com versions.stable nunca casa e o retry não acontece.
    info = formula_info(full)
    stable = (info.get('versions') or {}).get('stable')
    revision = info.get('revision')
    expected = f'{stable}_{revision}' if revision else stable
    return any(item.get('version') in (stable, expected)
               for item in (info.get('installed') or []))


# Testes que executam benchmark ou penduram no sandbox do runner: a validação
# fica por conta do brew linkage. highway compila e roda benchmark.cc;
# zerobrew ('zb --version') e gradle estouram o timeout do brew test.
NO_TEST = {'highway', 'zerobrew', 'gradle'}


def has_test_block(short):
    # Fórmulas de taps terceiros podem não definir 'test do'; brew test falha
    # com "defines no test" e o membro ficaria pendente para sempre.
    if short in NO_TEST:
        return False
    source = (TAP_ROOT / 'Formula' / (short + '.rb')).read_text()
    return re.search(r'^\s*test do\b', source, re.M) is not None


def missing_bottles(full, tap):
    # --build-bottle recusa o install quando alguma dep não tem bottle
    # ("cannot be installed from bottles and must be built from source") —
    # dep nunca publicada, ou cujo bloco saiu por asset ausente. Falhar aqui
    # perde a run inteira do membro; adiar deixa a dep sair pelo dono.
    missing = []
    for dep in run('brew', 'deps', '--formula', '--full-name', '--include-build',
                   '--include-test', full, capture=True).split():
        if not dep.startswith(tap + '/'):
            continue  # dep do core sempre tem bottle
        short = dep.split('/')[-1]
        formula = TAP_ROOT / 'Formula' / (short + '.rb')
        if not formula.is_file() or 'bottle do' in formula.read_text():
            continue
        # Keg na mesma versão da fórmula: o brew a considera satisfeita e nem
        # tenta o upgrade, então o --build-bottle passa (é o caso do llvm da
        # máquina servindo o rust). Versão antiga não serve: o brew tentaria
        # atualizar da fonte e recusaria.
        if stable_version_installed(dep):
            continue
        missing.append(short)
    return missing


def cache_downloaded_bottle(archive, short, asset):
    # brew procura <nome>--<versão>.<tag>.bottle.tar.gz no cache. Copiar o
    # tarball já baixado para inspeção evita baixar openjdk/ghidra duas vezes;
    # se o nome não casar o brew simplesmente baixa de novo (só ineficiente).
    if not asset.startswith(short + '-'):
        return
    try:
        cache = Path(run('brew', '--cache', capture=True).strip())
        target = cache / (short + '--' + asset[len(short) + 1:])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(archive, target)
    except Exception as err:
        print(f'Cache de bottle não aproveitado para {short}: {err}', flush=True)


def try_adopt_published_bottle(name, idx, tap, full, short, release, fragment,
                               fps, done):
    # Antes de recompilar só porque o fp mudou, tenta provar que o bottle da
    # mesma versão ainda é o artefato correto: a fórmula embutida no tarball
    # precisa ser byte-a-byte a normalizada atual (incluindo revisionless
    # changes e flags), e o binário precisa passar no test/linkage contra as
    # deps runtime atuais já instaladas. Falha em qualquer etapa -> build real.
    entry = done.get(short) or {}
    asset = entry.get('asset')
    if not asset:
        return False
    rb = TAP_ROOT / 'Formula' / (short + '.rb')
    if not rb.is_file():
        return False
    current = rb.read_text()
    if not bottle_matches_version(current, short, asset):
        return False
    assets = release_assets(release['id'])
    asset_map = {item['name']: item for item in assets}
    info = asset_map.get(asset)
    formula_info_asset = asset_map.get(f'Formula-{short}.rb')
    if not info or not formula_info_asset:
        return False
    archive_dir = WORK / 'adopted-evidence'
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive = archive_dir / asset
    try:
        try:
            download(info['browser_download_url'], dest=archive)
        except Exception as err:
            print(f'[{idx}] {short}: evidência não baixou ({err}); reconstruindo',
                  flush=True)
            return False
        embedded = embedded_bottle_formula(archive, short)
        if embedded is None:
            print(f'[{idx}] {short}: bottle sem fórmula embutida; reconstruindo',
                  flush=True)
            return False
        if strip_bottle_block(embedded) != strip_bottle_block(current):
            print(f'[{idx}] {short}: fonte embutida diverge da atual; reconstruindo',
                  flush=True)
            return False
        if not external_patch_contents_unchanged(current, archive):
            print(f'[{idx}] {short}: sem prova de patches externos inalterados; '
                  'reconstruindo', flush=True)
            return False
        promoted_payload = fetch_if_present(
            formula_info_asset['browser_download_url'])
        if promoted_payload is None:
            print(f'[{idx}] {short}: Formula promovida indisponível; reconstruindo',
                  flush=True)
            return False
        grafted = graft_bottle_block(current, promoted_payload.decode())
        asset_names = set(asset_map)
        if ('bottle do' not in grafted
                or bottle_block_missing(grafted, short, asset_names)):
            print(f'[{idx}] {short}: bloco bottle promovido inválido; reconstruindo',
                  flush=True)
            return False
        rb.write_text(grafted)
        cache_downloaded_bottle(archive, short, asset)
        try:
            brew_install('--force-bottle', '--include-test',
                         '--ignore-dependencies', full)
            verify_poured(full, name)
            if has_test_block(short):
                run('brew', 'test', full)
            run('brew', 'linkage', '--test', full)
        except Exception as err:
            # A fonte é a mesma, mas a ABI não sobreviveu às deps atuais (ou o
            # teste reprovou). Restaura a fórmula sem bottle e cai no build real.
            print(f'[{idx}] {short}: bottle existente reprovou na validação '
                  f'({err}); reconstruindo', flush=True)
            rb.write_text(current)
            subprocess.run(['brew', 'uninstall', '--force',
                            '--ignore-dependencies', short],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False,
                           env={**os.environ, 'HOMEBREW_NO_AUTOREMOVE': '1'})
            return False
        fragment[short] = {'fp': fps[name], 'asset': asset}
        upload_asset(release['id'], rb, f'Formula-{short}.rb')
        print(f'[{idx}] {short}: bottle existente validado; adotado sem rebuild',
              flush=True)
        return True
    finally:
        try:
            archive.unlink()
        except FileNotFoundError:
            pass


def brew_install(*args, cmd='install'):
    # A imagem do runner já tem binários em /usr/local/bin (aws, azcopy...) que
    # conflitam com brew link: o keg é construído, o install sai com erro só
    # no link e link --overwrite sobrescreve na VM descartável. O retry só faz
    # sentido com o keg instalado — falha de compile/download não tem o que
    # linkar e o erro original precisa propagar.
    try:
        run('brew', cmd, *args)
    except subprocess.CalledProcessError:
        short = args[-1].split('/')[-1]
        if not keg_installed(short) or not stable_version_installed(args[-1]):
            raise
        run('brew', 'link', '--overwrite', short)


def wait_left(deadline):
    # Segundos até o prazo compartilhado do shard; 0 quando não há prazo (1ª
    # passada ou modo local) — a consulta vira única e o membro é adiado.
    return 0 if deadline is None else max(0.0, deadline - time.monotonic())


def wait_for_publish(release, dep_short, timeout=0, interval=120,
                     expected_fp=None):
    # Dep pertence a outro shard e está no build_set desta run: o dono vai
    # publicá-la; compilar localmente duplicaria o trabalho (llvm@21 = horas).
    # Espera a entrada no manifesto e adota o .rb promovido ao aparecer. O
    # timeout padrão é 0 (consulta única): o chamador adia o membro em vez de
    # ficar parado, e a segunda passada reaproveita o que o dono publicou.
    # O TTL do manifesto é menor que o intervalo de poll para não repetir o
    # download de todos os fragmentos a cada dep do mesmo membro.
    deadline = time.monotonic() + timeout
    while True:
        assets = release_assets(release['id'])
        asset_map = {asset['name']: asset['browser_download_url']
                     for asset in assets}
        manifest_fps = ({dep_short: expected_fp} if expected_fp else None)
        entry = (combined_manifest(release, assets, ttl=110, fps=manifest_fps)
                 .get(dep_short) or {})
        rb = TAP_ROOT / 'Formula' / (dep_short + '.rb')
        current = rb.read_text() if rb.exists() else ''
        if published_bottle_matches_formula(dep_short, entry, asset_map, current,
                                            expected_fp):
            asset_name = f'Formula-{dep_short}.rb'
            if asset_name not in asset_map:
                if 'bottle do' in current and not bottle_block_missing(
                        current, dep_short, asset_map):
                    print(f'Dep publicada por outro shard; adotada: {dep_short}',
                          flush=True)
                    return True
                print(f'Formula-{dep_short}.rb ainda não publicada; '
                      'aguardando o dono', flush=True)
            else:
                fetched = fetch_if_present(asset_map[asset_name])
                if fetched is not None:
                    source = repair_bottle_urls(fetched.decode(), asset_map)
                    # Manifesto e .rb podem vir de runs diferentes: adotar um .rb
                    # sem bloco — ou cujo bottle não existe — faria o brew cair
                    # para a fonte em cada shard (llvm/z3).
                    if 'bottle do' not in source:
                        print(f'Dep {dep_short} publicada sem bloco bottle; '
                              'aguardando o dono republicar', flush=True)
                    elif not bottle_block_missing(source, dep_short, asset_map):
                        rb.write_text(source)
                        print(f'Dep publicada por outro shard; adotada: {dep_short}',
                              flush=True)
                        return True
                    else:
                        print(f'Dep {dep_short} publicada sem o bottle correspondente; '
                              'aguardando o dono republicar', flush=True)
                else:
                    print(f'Asset {asset_name} listado mas ainda indisponível; '
                          'aguardando propagação', flush=True)
        if time.monotonic() >= deadline:
            return False
        print(f'Aguardando dep de outro shard: {dep_short}', flush=True)
        time.sleep(interval)


def validation_dep_names(name, runtime_graph, test_graph, include_test=True):
    # Deps necessárias para validar um bottle já construído: runtime do alvo e
    # ferramentas invocadas pelo test block, mais o fechamento RUNTIME delas.
    # Build deps do alvo ficam fora — o binário já existe e não será compilado.
    if not runtime_graph:
        return None
    direct = list(runtime_graph.get(name, []))
    if include_test:
        direct += (test_graph or {}).get(name, [])
    seen, stack = set(), list(direct)
    while stack:
        dep = stack.pop()
        if dep in seen:
            continue
        seen.add(dep)
        stack.extend(runtime_graph.get(dep, []))
    return list(seen)


def install_missing_deps(full, tap, order_index, release=None,
                         build_set_shorts=(), wait_deadline=None, fps=None,
                         upgrade_outdated=False, dep_names=None):
    # --build-bottle exige bottle em toda dep instalável: pré-instala as
    # ausentes sempre com --force-bottle (despeja bottle adotado/publicado e
    # nunca compila dependência), deixando o install final tratar só do alvo.
    # --ignore-dependencies: a lista já é o fechamento transitivo em ordem
    # topológica, e a travagem de deps do brew conflita consigo mesma quando
    # a árvore mistura dep qualificada com dep curta de .rb antigo promovido
    # ('already locked' -> auto-deadlock).
    installed = set(run('brew', 'list', '--formula', capture=True).split())
    if dep_names is None:
        all_deps = run('brew', 'deps', '--formula', '--full-name',
                       '--include-build', '--include-test', full,
                       capture=True).split()
    else:
        all_deps = list(dep_names)
    fp_by_short = {short_name(name): fp for name, fp in (fps or {}).items()}
    for dep_short in sorted({dep.split('/')[-1] for dep in all_deps},
                            key=lambda d: order_index.get(d, 0)):
        dep_full = tap + '/' + dep_short
        outdated = False
        if dep_short in installed:
            if not upgrade_outdated or stable_version_installed(dep_full):
                continue
            # No modo local a máquina já tem kegs antigos. --build-bottle
            # exige a versão da fórmula; upgrade --force-bottle atualiza sem
            # remover dependentes nem compilar a dependência da fonte.
            outdated = True
        if dep_short in build_set_shorts:
            # Toda fórmula do build_set tem UM dono, e só ele compila. Fora do
            # dono — ou no próprio dono quando o build dela falhou/foi adiado —
            # a dep nunca é compilada aqui: adota-se o bottle publicado ou o
            # membro é adiado. Sem essa regra a dep leve (z3) caía no fallback
            # local de cada consumidor e era compilada em paralelo em N shards
            # enquanto o dono publicava o mesmo bottle.
            # llvm é CI_UNBUILDABLE: se o bottle da versão corrente não existe
            # no início da consulta, nenhum shard desta run vai publicá-lo.
            # Não faz sentido a segunda passada parada até o fim do orçamento;
            # o builder dedicado publica fora da esteira e a próxima run adota.
            timeout = 0 if dep_short in CI_UNBUILDABLE else wait_left(wait_deadline)
            if not wait_for_publish(release, dep_short, timeout=timeout,
                                    expected_fp=fp_by_short.get(dep_short)):
                raise Deferred(f'{dep_short} ainda não publicada')
        try:
            if outdated:
                brew_install('--force-bottle', dep_full, cmd='upgrade')
            else:
                brew_install('--force-bottle', '--ignore-dependencies', dep_full)
        except subprocess.CalledProcessError as err:
            # Dependência nunca é compilada aqui: compilação pertence ao membro
            # dono no shard dele. Se o bottle não despejou, o membro fica
            # pendente para a próxima passada/run em vez de duplicar horas de
            # compilação em paralelo (llvm/openssl@4).
            raise Deferred(f'{dep_short} não despejou o bottle publicado') from err
        # O brew pode puxar transitivas pelo caminho: relê a lista real.
        installed = set(run('brew', 'list', '--formula', capture=True).split())


def adoptable_ci_unbuildable(short, done, asset_names, assets):
    # Membro fora do orçamento do CI (llvm não cabe em 6h nem em 3 shards): se
    # a versão corrente já tem bottle íntegro publicado, o shard pode adotá-lo
    # em vez de deixar o membro pendente para sempre. Checagens: entrada no
    # manifesto combinado (passou pela validação da esteira alguma vez), asset
    # presente no release, nome casando com a versão da fórmula corrente (um
    # bump upstream invalida a adoção — o bottle velho não serve para a versão
    # nova) e sha256 do bloco igual ao digest do asset (a lição do openjpeg:
    # bloco apontando para asset de outro conteúdo derruba o despejo).
    entry = done.get(short) or {}
    asset = entry.get('asset')
    if not asset or asset not in asset_names:
        return None
    rb = TAP_ROOT / 'Formula' / (short + '.rb')
    if not rb.exists():
        return None
    source = rb.read_text()
    # Nome derivado da versão corrente: o .rb do shard é a fonte normalizada
    # SEM o bloco bottle promovido (o transform o remove para membros do
    # build_set), então bottle_assets não resolve aqui. Nossos bottles usam
    # sempre root_url + nome padrão, nunca url explícita por arquivo.
    version = formula_version(source)
    if not version:
        return None
    revision = re.search(r'^  revision (\d+)\s*$', source, re.M)
    suffixes = [f'_{revision.group(1)}'] if revision else []
    suffixes.append('')
    expected = {f'{short}-{version}{suffix}.{tag}.bottle.tar.gz'
                for suffix in suffixes for tag in (BOTTLE_TAG, 'all')}
    if asset not in expected:
        return None
    # Checagem bônus quando a fonte tem sha tahoe (ex.: fórmula promovida no
    # modo local): digest do asset divergente denuncia substituição fora da
    # esteira. Sem sha na fonte a validação fica pela versão — a consistência
    # sha↔asset do despejo é garantia do bloco promovido, independente daqui.
    sha = re.search(r'sha256[^\n]*tahoe:\s+"([0-9a-f]{64})"', source)
    info = next((a for a in assets if a['name'] == asset), None)
    digest = (info or {}).get('digest') or ''
    if sha and digest.startswith('sha256:') and digest[len('sha256:'):] != sha.group(1):
        return None
    return asset


def build_shard(idx, local=False):
    checks()
    if not local:
        # O uninstall da limpeza precisa carregar as fórmulas instaladas. Se o
        # tap core ainda não existe no runner, o próprio uninstall dispara um
        # clone grande de homebrew-core fora do retry e pode morrer em rede
        # antes mesmo do shard começar. Clona primeiro com retry; sem update,
        # para não migrar azure-cli/casks antes da limpeza.
        retry('brew', 'tap', '--force', 'homebrew/core')
        clean_ci_runner()
    started = time.monotonic()
    budget = None if local else BUILD_BUDGET_SECONDS
    owner, repository, tap = repo_tap()
    WORK.mkdir(exist_ok=True)
    if local:
        # Máquina do usuário: brew uninstall dispara autoremove por padrão e
        # removeria dependências órfãs além do membro pedido. O modo local só
        # pode mexer no keg explicitamente autorizado em PIPELINE_LOCAL_REBUILD.
        os.environ.setdefault('HOMEBREW_NO_AUTOREMOVE', '1')
        recover_tap(owner, repository)
    if not local:
        # A máquina local usa o plan.json já publicado; brew update explícito
        # ignora HOMEBREW_NO_AUTO_UPDATE e pode migrar fórmulas do usuário
        # para casks/instalar dependências fora do escopo autorizado.
        brew_update()
    retry('brew', 'tap', '--force', 'homebrew/core')
    release, plan_data = load_plan()
    if local:
        # Cópia do tap em .work: o build escreve Formula/Patches/Aliases nela e
        # o checkout do usuário fica limpo (pull seguinte não conflita).
        global TAP_ROOT
        TAP_ROOT = WORK / 'tap-local'
        if TAP_ROOT.exists():
            shutil.rmtree(TAP_ROOT)
        TAP_ROOT.mkdir(parents=True)
        for item in ('Formula', 'Patches', 'Aliases'):
            if (ROOT / item).is_dir():
                shutil.copytree(ROOT / item, TAP_ROOT / item, symlinks=True)
        for item in ('formula_renames.json', 'LICENSE.homebrew-core.txt'):
            if (ROOT / item).exists():
                shutil.copy2(ROOT / item, TAP_ROOT / item)
    reusable = plan_data['reusable']
    fps = plan_data['fps']
    file_owner = plan_data['file_owner']
    build_set = set(plan_data['build_set'])
    if local:
        # PIPELINE_LOCAL_REBUILD/rebuild.txt forçam membros para dentro do
        # build_set mesmo num plan.json antigo que ainda os tinha como
        # publicados — sem isso eles cairiam no ramo de despejo em vez do
        # ramo de compilação.
        forced_shorts = local_forced_shorts()
        forced_names = {n for n in plan_data['order']
                        if short_name(n) in forced_shorts}
        build_set |= forced_names
        # Máquina própria: assume o build_set inteiro na ordem da jornada,
        # publicando no fragmento 'local' — o plan combina todos os fragmentos.
        members = prioritize([[n for n in plan_data['order'] if n in build_set]],
                             plan_data['graph'], build_set)[0]
        # PIPELINE_LOCAL_ONLY=fizz,watchman limita a este subconjunto: a fila
        # inteira incluiria builds de horas (node) quando só uma cadeia pequena
        # interessa. Deps fora da lista entram normalmente como dependências.
        only = {x.strip() for x in
                os.environ.get('PIPELINE_LOCAL_ONLY', '').split(',') if x.strip()}
        if only:
            members = [n for n in members if short_name(n) in only]
    else:
        members = plan_data['shards'][idx]
    order_index = {short_name(n): i for i, n in enumerate(plan_data['order'])}
    # Retomada dentro do mesmo run: fragmentos e manifesto anteriores dizem o
    # que já foi publicado por qualquer shard e não precisa repetir.
    assets = release_assets(release['id'])
    asset_names = {asset['name'] for asset in assets}
    done = combined_manifest(release, assets, fps=fps)
    write_formula_dir(plan_data)
    if local:
        apply_local_formula_overrides()
    # Sanitiza .rb promovidos cujo bottle aponta para asset ausente no release
    # (órfão de publish anterior ou dep que outro shard ainda não publicou):
    # sem o bloco bottle o brew compila da fonte em vez de falhar no 404 — e
    # um 404 faz cada shard compilar a mesma fórmula por conta própria.
    for dep_rb in (TAP_ROOT / 'Formula').glob('*.rb'):
        source = dep_rb.read_text()
        if 'bottle do' in source and bottle_block_missing(source, dep_rb.stem,
                                                          asset_names):
            dep_rb.write_text(strip_bottle_block(source))
    link_own_tap(owner, repository, tap)
    frag_name = 'manifest-local.json' if local else f'manifest-{idx}.json'
    # Funde o fragmento anterior: as entradas são o checkpoint do shard e
    # precisam sobreviver a um publish que falhe em consolidar — zerar o
    # arquivo apagaria do combinado tudo que runs anteriores publicaram.
    fragment = {}
    frag_asset = next((a for a in assets if a['name'] == frag_name), None)
    if frag_asset:
        fetched = fetch_if_present(frag_asset['browser_download_url'])
        if fetched:
            fragment = json.loads(fetched)
    failed = []
    out_dir = WORK / f'out-{idx}'
    out_dir.mkdir(exist_ok=True)
    frag_path = out_dir / frag_name
    root_url = f'https://github.com/{repo()}/releases/download/{TAG}'
    deferred = []
    # Prazo compartilhado da espera por deps de outro shard: só a segunda
    # passada espera, e nunca além do orçamento (o job morre em 6h e levaria
    # o membro em voo junto).
    wait_deadline = None if not budget else started + budget - 300
    # Mesma lista que o plan usa: aqui ela impede o atalho de "já publicado"
    # de descartar um membro que precisa ser reconstruído de propósito.
    forced = forced_file_members()
    if local:
        # Pedido da máquina: o membro é refeito mesmo com fp igual ao publicado
        # (o bottle existe, mas é justamente ele que precisa ser substituído).
        forced |= local_rebuild_targets()

    def attempt(name, wait=False):
        short = short_name(name)
        full = tap + '/' + short
        if not local and short in CI_UNBUILDABLE:
            # Não cabe no limite de 6h: tentar só queima o runner inteiro e
            # termina em timeout, sem bottle. O bottle publicado continua
            # válido para os dependentes; a reconstrução fica para o builder
            # dedicado (modo local, sem orçamento). Quando a versão corrente
            # já tem bottle íntegro no release, o shard o adota com o fp do
            # plan: sem o registro o membro nunca saía da lista de pendentes
            # (a cascata de fp muda a cada dep republicada e o CI nunca pode
            # reconstruir), bloqueando a migração dos dependentes para sempre.
            asset = adoptable_ci_unbuildable(short, done, asset_names, assets)
            if asset:
                fragment[short] = {'fp': fps[name], 'asset': asset}
                print(f'[{idx}] {short}: fora do CI — bottle publicado adotado; '
                      'a reconstrução segue com o builder dedicado', flush=True)
                frag_path.write_text(json.dumps(fragment, indent=2))
                upload_asset(release['id'], frag_path, frag_name)
            else:
                print(f'[{idx}] {short}: fora do CI — excede o limite de 6h do job; '
                      'reconstruir no builder dedicado', flush=True)
            return
        if short in forced:
            # rebuild.txt (ou PIPELINE_LOCAL_REBUILD) pediu reconstrução
            # explícita: o fp igual não vale como "já publicado" (o bottle
            # existe mas está quebrado, ex.: python@3.14 ligado a um libintl
            # que a dep não fornece mais).
            print(f'[{idx}] {short}: rebuild forçado; ignorando o atalho de '
                  'já publicado', flush=True)
        elif (done.get(short) or {}).get('fp') == fps[name]:
            print(f'[{idx}] {short}: já publicado; pulando', flush=True)
            return
        try:
            process_member(name, idx, tap, full, short, build_set, reusable,
                           release, fragment, order_index, root_url, fps,
                           local, wait_deadline if wait else None, done=done,
                           runtime_graph=plan_data.get('runtime_graph'),
                           test_graph=plan_data.get('test_graph'))
        except Skipped as why:
            print(f'[{idx}] {short}: pulado — {why}', flush=True)
        except Deferred as dep:
            deferred.append(name)
            print(f'[{idx}] {short}: adiado — {dep}', flush=True)
        except Exception as err:
            # Falha isola o membro: ele fica pendente e o shard segue — todo o
            # trabalho publicado sobrevive e o re-run refaz só os falhos.
            # Qualquer exceção por membro (brew, rede, dado inesperado) vira
            # pendente; KeyboardInterrupt/SystemExit seguem fatais e permitem
            # cancelamento do job.
            failed.append(short)
            print(f'[{idx}] {short}: FALHOU — {err}', flush=True)
        else:
            print(f'[{idx}] {short}: ok', flush=True)
        frag_path.write_text(json.dumps(fragment, indent=2))
        upload_asset(release['id'], frag_path, frag_name)

    try:
        for name in members:
            if file_owner[short_name(name)] != name:
                continue
            if budget and time.monotonic() - started > budget:
                print(f'[{idx}] Orçamento de {BUILD_BUDGET_SECONDS // 3600}h '
                      'esgotado; restantes ficam para a próxima run', flush=True)
                break
            attempt(name)
        # Segunda passada: espera o dono publicar a dep (até o prazo do shard) em
        # vez de sair sem fazer nada — o bottle aparece no meio da run.
        for name in list(deferred):
            if budget and time.monotonic() - started > budget:
                break
            if file_owner[short_name(name)] != name:
                continue
            attempt(name, wait=True)
        if failed:
            raise RuntimeError(
                f'Shard {idx}: membros falharam e seguem pendentes: '
                + ', '.join(failed))
    finally:
        # Devolve o clone do usuário mesmo com falha: o tap não pode continuar
        # apontando para .work, que a próxima run apaga.
        if local:
            restore_tap()


def process_member(name, idx, tap, full, short, build_set, reusable, release,
                   fragment, order_index, root_url, fps, local=False,
                   wait_deadline=None, done=None, runtime_graph=None,
                   test_graph=None):
    if local:
        if formula_info(full).get('installed'):
            if short not in local_rebuild_targets():
                raise Skipped('já instalado nesta máquina; '
                              'use PIPELINE_LOCAL_REBUILD para refazer')
            # Pedido explícito: o keg atual não serve (bottle publicado sem
            # bloco ou quebrado) e o --build-bottle não pode reaproveitá-lo.
            # Só este é removido, e o install abaixo o recoloca.
            print(f'[{idx}] {short}: rebuild local pedido; '
                  'removendo o keg atual', flush=True)
            # Nome curto: o keg pode ter vindo do homebrew/core (a máquina
            # é do usuário) e o brew só o encontra sem a qualificação de tap.
            run('brew', 'uninstall', '--force', '--ignore-dependencies', short)
        # Dep instalada em versão de outro tap, bottle ausente, conflito de
        # tap: o --build-bottle recusaria no meio do caminho. O dry-run
        # detecta antes e o membro é pulado com a razão.
        probe = subprocess.run(
            ['brew', 'install', '--dry-run', '--build-bottle', '--include-test',
             full], cwd=ROOT, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT)
        if probe.returncode != 0:
            lines = [ln for ln in probe.stdout.splitlines() if ln.strip()]
            reason = next((ln for ln in lines if 'Error' in ln),
                          lines[-1] if lines else 'brew recusou o install')
            raise Skipped('brew recusaria: ' + reason.strip()[:160])
    if name in build_set and not reusable[name]:
        # Deps resolvem pelo tap: as com bottle publicado despejam; as que
        # outro shard ainda compila são adotadas quando publicarem, senão o
        # membro é adiado (só o shard dono compila).
        adopt_bottles(release, full, TAP_ROOT / 'Formula', fps)
        tab = formula_info(full).get('installed') or []
        if not local and tab and not all(item.get('poured_from_bottle')
                                        for item in tab):
            # Já foi compilado como dep de outro membro: refaz com test deps.
            # (reinstall não aceita --ignore-dependencies; uninstall+install
            # equivale e evita o auto-deadlock da travagem de deps.) No modo
            # local nada é desinstalado: um keg da máquina nunca é tocado.
            run('brew', 'uninstall', '--force', '--ignore-dependencies', full)
        if not local and done is not None and (done.get(short) or {}).get('asset'):
            # Adoção valida um binário que já existe; só runtime+test deps são
            # necessárias. Não bloqueie a validação em rust/llvm/cmake quando
            # eles eram apenas ferramentas da compilação original.
            validation_deps = validation_dep_names(
                name, runtime_graph, test_graph,
                include_test=has_test_block(short))
            install_missing_deps(full, tap, order_index, release,
                                 {short_name(n) for n in build_set},
                                 wait_deadline, fps=fps,
                                 upgrade_outdated=local,
                                 dep_names=validation_deps)
            if try_adopt_published_bottle(name, idx, tap, full, short,
                                          release, fragment, fps, done):
                return
        install_missing_deps(full, tap, order_index, release,
                             {short_name(n) for n in build_set}, wait_deadline,
                             fps=fps, upgrade_outdated=local)
        missing = missing_bottles(full, tap)
        if missing:
            # --build-bottle exige bottle em TODA dep. Construir sem o flag
            # não resolve: o `brew bottle --no-rebuild` recusa keg instalado
            # sem --build-bottle ("Formula was not installed with
            # `--build-bottle`"). A saída é a dep ganhar bottle válido, o que
            # rebuild.txt pede explicitamente.
            raise Deferred('sem bottle para: ' + ', '.join(sorted(missing)))
        # Sem --ignore-dependencies: o flag chega ao filho de build e zera
        # HOMEBREW_DEPENDENCIES (build.rb retorna antes de expand_deps) — o
        # superenv fica sem os opt_bin/pkgconfig das deps e compilações morrem
        # na hora (cmake ENOENT, configure não acha .pc). As deps já foram
        # pré-instaladas em ordem, então a resolução aqui só valida o grafo.
        install_args = ['--build-bottle', '--include-test']
        if local:
            # Uma compilação local pode levar dias (llvm); sem --keep-tmp uma
            # falha na reta final apaga o único artefato que permitiria
            # diagnosticar/retomar sem recomeçar do zero.
            install_args.append('--keep-tmp')
        brew_install(*install_args, full)
        # O brew não roda post_install quando o install é --build-bottle
        # (formula_installer.rb: "Not running 'post_install' as we're building
        # a bottle") — ele fica para o despejo na máquina final. Mas o teste e
        # o linkage rodam aqui e agora, contra o keg cru: o test do ruby espera
        # o dylib id que o post_install reescreve para o opt versionado e
        # falhava sempre. Roda explicitamente — o efeito é o mesmo que o
        # usuário veria ao despejar o bottle (e no-op quando não há
        # post_install definido).
        run('brew', 'postinstall', full)
        if has_test_block(short):
            run('brew', 'test', full)
        run('brew', 'linkage', '--test', full)
        out = WORK / f'pkg-{idx}' / short
        # Limpa no início do membro: um json/tarball de run anterior (outra
        # versão) contamina o glob e o "len != 1" derrubava um build de horas
        # depois de pronto — foi o que aconteceu com o llvm 23.1.6. Artefatos
        # desta tentativa continuam no diretório se uma etapa posterior falhar.
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True, exist_ok=True)
        run('brew', 'bottle', '--json', '--no-rebuild',
            '--root-url=' + root_url, full, cwd=out)
        metadata = list(out.glob('*.bottle.json'))
        if len(metadata) != 1:
            raise RuntimeError('Metadados de bottle inesperados: ' + name)
        run('brew', 'bottle', '--merge', '--write', '--no-commit', metadata[0])
        files = formula_info(full)['bottle']['stable']['files']
        bottle = files.get('tahoe') or files.get('all')
        if bottle is None:
            raise RuntimeError('Bottle Intel Tahoe ausente: ' + name)
        archives = list(out.glob('*.bottle.tar.gz'))
        if len(archives) != 1:
            raise RuntimeError('Arquivo de bottle inesperado: ' + name)
        archive = archives[0]
        if hashlib.sha256(archive.read_bytes()).hexdigest() != bottle['sha256']:
            raise RuntimeError('Checksum inválido: ' + name)
        # O basename da URL vem codificado (openssl%403-...): decodifica para
        # o nome real que o GitHub grava e que o brew decodifica ao baixar.
        filename = urllib.parse.unquote(
            Path(urllib.parse.urlparse(bottle['url']).path).name)
        target = archive.with_name(filename)
        if target != archive:
            archive.rename(target)
        # Checkpoint imediato: bottle, metadado da fórmula e manifesto do shard.
        uploaded = upload_asset(release['id'], target, filename)
        fragment[short] = {'fp': fps[name], 'asset': uploaded['name']}
        upload_asset(release['id'], TAP_ROOT / 'Formula' / (short + '.rb'),
                     f'Formula-{short}.rb')
    else:
        # Reutilizado ou inalterado: despeja o bottle oficial/publicado e
        # valida que funciona dentro do grafo do tap.
        adopt_bottles(release, full, TAP_ROOT / 'Formula', fps)
        install_missing_deps(full, tap, order_index, release,
                             {short_name(n) for n in build_set}, wait_deadline,
                             fps=fps, upgrade_outdated=local)
        # --include-test traz as test deps que brew test exige instaladas.
        brew_install('--force-bottle', '--include-test',
                     '--ignore-dependencies', full)
        verify_poured(full, name)
        if has_test_block(short):
            run('brew', 'test', full)
        run('brew', 'linkage', '--test', full)
        if reusable[name]:
            upload_asset(release['id'], TAP_ROOT / 'Formula' / (short + '.rb'),
                         f'Formula-{short}.rb')
            fragment[short] = {'fp': fps[name], 'reused': True}


def delete_release_asset(asset):
    # A listagem do release pode estar alguns minutos velha ou o upload de outro
    # shard já ter substituído/deletado o asset. 404 no DELETE significa que o
    # objetivo final já é verdadeiro; publish precisa ser idempotente.
    try:
        api(f"/repos/{repo()}/releases/assets/{asset['id']}", method='DELETE')
    except ApiError as err:
        if err.code != 404:
            raise
        print('Asset já removido; ignorando:', asset['name'], flush=True)


def publish():
    checks()
    WORK.mkdir(exist_ok=True)
    owner, repository, tap = repo_tap()
    retry('brew', 'tap', '--force', 'homebrew/core')
    core = Path(run('brew', '--repository', 'homebrew/core', capture=True).strip())
    licenses = [p for p in (core / 'LICENSE.txt', core / 'LICENSE') if p.is_file()]
    if licenses:
        shutil.copyfile(licenses[0], ROOT / 'LICENSE.homebrew-core.txt')
    release = release_for_tag()
    assets = {asset['name']: asset for asset in release_assets(release['id'])}
    if 'plan.json' not in assets:
        raise RuntimeError('plan.json ausente no release; execute plan primeiro.')
    plan_data = json.loads(download(assets['plan.json']['browser_download_url']))
    order = plan_data['order']
    reusable = plan_data['reusable']
    fps = plan_data['fps']
    file_owner = plan_data['file_owner']
    manifest = combined_manifest(release, list(assets.values()), fps=fps)
    # short -> chave do membro dono do arquivo Formula/<short>.rb.
    member_shorts = {short_name(name): name for name in order
                     if file_owner[short_name(name)] == name}
    # Membros removidos do catálogo perdem entrada no manifesto e os assets.
    manifest = {k: v for k, v in manifest.items() if k in member_shorts}
    formula_dir = TAP_ROOT / 'Formula'
    formula_dir.mkdir(exist_ok=True)
    for stale_file in formula_dir.glob('*.rb'):
        if stale_file.stem not in member_shorts:
            stale_file.unlink()
    pending = []
    for short, key in member_shorts.items():
        entry = manifest.get(short) or {}
        stale = entry.get('fp') != fps[key]
        if not reusable[key] and entry.get('asset') not in assets:
            stale = True
        asset_name = f'Formula-{short}.rb'
        target = formula_dir / (short + '.rb')
        if asset_name in assets:
            source = repair_bottle_urls(
                download(assets[asset_name]['browser_download_url']).decode(),
                assets)
            grafted = graft_bottle_block(plan_data['normalized'][key], source)
            # O asset pode ter perdido o bloco num publish antigo. O arquivo do
            # repo ainda o tem e o plano o considera em dia: usa o do repo, e o
            # upload abaixo devolve o bloco ao asset.
            if 'bottle do' not in grafted and not stale and target.exists():
                atual = target.read_text()
                if 'bottle do' in atual:
                    grafted = graft_bottle_block(plan_data['normalized'][key], atual)
            # O bottle referenciado sumiu do release (ou o bloco veio de outra
            # versão da fórmula e a URL derivada mudou)? Publicar o .rb assim
            # quebraria todo install com 404 e cada shard compilaria da fonte:
            # remove o bloco e o cliente compila até o rebuild completar.
            # Só para membro que vai ser reconstruído (stale): num membro em
            # dia o manifesto já garante que o asset existe, e apagar o bloco
            # ali era o que sumia com bottles válidos a cada publish.
            if stale and bottle_block_missing(grafted, short, assets):
                grafted = strip_bottle_block(grafted)
            if grafted != source:
                # Propaga o formato novo (deps qualificadas) mantendo o bottle
                # publicado; o asset é renovado para que shards adotem o .rb
                # atualizado em vez do formato legado com deps curtas.
                refresh = WORK / asset_name
                refresh.write_text(grafted)
                upload_asset(release['id'], refresh, asset_name)
                source = grafted
            target.write_text(source)
        elif not target.exists() and reusable[key]:
            # Arquivo de membro reutilizado é autossuficiente (bottle upstream);
            # membro novo sem bottle construído fica ausente até o build.
            target.write_text(plan_data['normalized'][key])
        if stale:
            pending.append(short)
    # Patch files embutidos viajam no plan; remove os não mais referenciados.
    keep_patches = set(plan_data.get('patches') or {})
    for stale in (ROOT / 'Patches').rglob('*') if (ROOT / 'Patches').is_dir() else []:
        if stale.is_file() and str(stale.relative_to(ROOT)) not in keep_patches:
            stale.unlink()
    for rel, content in (plan_data.get('patches') or {}).items():
        dest = TAP_ROOT / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content)
    write_aux_files(plan_data.get('aliases') or {}, plan_data.get('renames') or {})
    keep = {'plan.json', 'manifest.json'}
    keep.update(f'manifest-{i}.json' for i in range(SHARDS))
    keep.add('manifest-local.json')
    keep.update(f'Formula-{s}.rb' for s in member_shorts)
    keep.update(entry['asset'] for entry in manifest.values() if entry.get('asset'))
    # Bottle de membro atual nunca é órfão: o Formula-*.rb promovido pode
    # referenciá-lo mesmo quando a entrada do manifesto perdeu o campo asset —
    # deletar aqui deixava o tap inteiro quebrado com 404 até o próximo build.
    member_prefixes = tuple(short + '-' for short in member_shorts)
    for asset in assets.values():
        name = asset['name']
        if name in keep or (name.endswith('.bottle.tar.gz')
                            and name.startswith(member_prefixes)):
            continue
        print('Removendo asset órfão:', name, flush=True)
        delete_release_asset(asset)
        invalidate_release_assets(release['id'])
    manifest_path = WORK / 'manifest.json'
    manifest_path.parent.mkdir(exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
    upload_asset(release['id'], manifest_path, 'manifest.json')
    snapshot = {'tap': tap,
                'fingerprint': hashlib.sha256(json.dumps(
                    {'roots': plan_data['roots'], 'fps': fps},
                    sort_keys=True).encode()).hexdigest(),
                'tag': TAG, 'core_commit': plan_data['core_commit'],
                'roots': plan_data['roots'], 'order': order,
                'reused': sorted(key for key in member_shorts.values() if reusable.get(key)),
                'pending': sorted(pending)}
    (ROOT / 'snapshot.json').write_text(json.dumps(snapshot, indent=2) + '\n')
    run('git', 'config', 'user.name', 'github-actions[bot]')
    run('git', 'config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
    add_paths = ['Formula', 'snapshot.json', 'LICENSE.homebrew-core.txt']
    for extra in ('Patches', 'Aliases', 'formula_renames.json'):
        if (ROOT / extra).exists():
            add_paths.append(extra)
    run('git', 'add', *add_paths)
    if subprocess.run(['git', 'diff', '--cached', '--quiet']).returncode == 0:
        print('Nenhuma alteração para promover.', flush=True)
        return
    run('git', 'commit', '-m', 'Update Intel Tahoe bottle snapshot')
    # O publish pode rodar horas depois do checkout (fila de runners): outra
    # run pode ter commitado antes e o push direto vira non-fast-forward.
    # Refaz o commit em cima da main atual — a árvore desta run prevalece,
    # pois snapshot e fórmulas vêm do manifesto que ela acabou de publicar.
    for attempt in range(3):
        try:
            run('git', 'push')
            break
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            print('Push rejeitado; refazendo sobre a main atual', flush=True)
            run('git', 'fetch', 'origin', 'main')
            run('git', 'reset', '--soft', 'origin/main')
            subprocess.run(['git', 'commit', '-m',
                            'Update Intel Tahoe bottle snapshot'],
                           cwd=ROOT, check=False)
    print('Snapshot promovido. Pendentes: ' +
          (', '.join(snapshot['pending']) or 'nenhum'), flush=True)


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else 'plan'
    if command == 'plan':
        plan()
    elif command == 'build':
        build_shard(int(sys.argv[2]))
    elif command == 'local':
        build_shard(0, local=True)
    elif command == 'publish':
        publish()
    else:
        raise RuntimeError('Subcomando inválido: ' + command)


if __name__ == '__main__':
    main()
