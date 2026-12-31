"""Verifica invariantes críticos sem Homebrew nem acesso a GitHub."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


def load(name):
    path = Path(__file__).with_name(name + '.py')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


p = load('pipeline')
client = load('install-binary')
sync = load('sync-installed')


class SafetyTests(unittest.TestCase):
    def test_scan_does_not_confuse_older_intel_with_exact_tahoe(self):
        installed = {'name': 'jq', 'tap': 'homebrew/core', 'installed': [{'version': '1.0'}]}
        current = {'name': 'jq', 'urls': {'stable': {'url': 'https://example.org/jq.tar.gz'}},
                   'bottle': {'stable': {'files': {'sequoia': {'url': 'old'}, 'arm64_tahoe': {'url': 'arm'}}}}}
        row = sync.classify(installed, current)
        self.assertTrue(row['candidate'])
        self.assertEqual(row['older_intel_bottle_tags'], ['sequoia'])
        current['bottle']['stable']['files']['all'] = {'url': 'universal'}
        self.assertFalse(sync.classify(installed, current)['candidate'])

    def test_disabled_and_foreign_formulae_not_added(self):
        current = {'name': 'jq', 'disabled': True, 'urls': {'stable': {'url': 'source'}}}
        self.assertFalse(sync.classify({'name': 'jq', 'tap': 'homebrew/core'}, current)['candidate'])
        current['disabled'] = False
        self.assertFalse(sync.classify({'name': 'jq', 'tap': 'other/tap'}, current)['candidate'])

    def test_plan_never_migrates_when_candidate_not_yet_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / '.work'
            work.mkdir()
            (root / 'snapshot.json').write_text(json.dumps({'tap': 'u/intel', 'order': ['jq']}))
            (work / 'intel-scan.json').write_text(json.dumps({'candidates': ['missing']}))
            with patch.object(sync, 'ROOT', root), patch.object(sync, 'WORK', work), \
                 patch.object(sync, 'platform_check'), patch.object(sync, 'brew') as commands:
                with self.assertRaisesRegex(SystemExit, 'ainda não publicou'):
                    sync.migration_plan()
                commands.assert_not_called()

    def test_migration_download_failure_keeps_existing_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = [{'full_name': 'u/intel/jq', 'action': 'reinstall', 'previous_origin': 'homebrew/core'}]
            def fail_on_fetch(*args, **kwargs):
                if args[0] == 'fetch':
                    raise RuntimeError('network down')
                return ''
            with patch.object(sync, 'WORK', Path(tmp)), \
                 patch.object(sync, 'migration_plan', return_value=({'tap': 'u/intel'}, [], plan, {})), \
                 patch.object(sync, 'brew', side_effect=fail_on_fetch) as commands:
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, 'network down'):
                    sync.migrate(True)
                self.assertEqual(commands.call_args.args, ('fetch', '--force-bottle', 'u/intel/jq'))

    def test_local_run_blocked_before_commands(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(p, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'execução local bloqueada'):
                p.main()
            run.assert_not_called()

    def test_ci_runner_is_cleaned_before_brew_update(self):
        # A imagem traz azure-cli como fórmula; se ainda estiver instalada no
        # brew update, a migração para cask instala deps fora do tap e compila
        # openssl@4 em todos os shards.
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}, clear=True), \
             patch.object(p, 'run', return_value='azure-cli\nopenssl@3\n') as run:
            p.clean_ci_runner()
        run.assert_any_call('brew', 'list', '--formula', capture=True)
        run.assert_any_call('brew', 'uninstall', '--force', '--ignore-dependencies',
                            'azure-cli', 'openssl@3')
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(p, 'run') as local_run:
            p.clean_ci_runner()
        local_run.assert_not_called()

    def test_ci_core_tap_exists_before_runner_cleanup(self):
        # No runner limpo o uninstall precisa carregar fórmulas do core; sem o
        # tap já presente, o próprio uninstall clona homebrew-core sem retry e
        # um timeout de rede derruba o shard no setup (build 0).
        events = []

        class StopHere(Exception):
            pass

        def stop_cleanup():
            events.append('clean')
            raise StopHere()

        def fake_retry(*args, **kwargs):
            events.append(args[:3])
            return ''

        with patch.object(p, 'checks'), \
             patch.object(p, 'retry', side_effect=fake_retry), \
             patch.object(p, 'clean_ci_runner', side_effect=stop_cleanup), \
             self.assertRaises(StopHere):
            p.build_shard(0)
        self.assertEqual(events, [('brew', 'tap', '--force'), 'clean'])

    def test_cycle_fails_before_build(self):
        with self.assertRaisesRegex(RuntimeError, 'Ciclo'):
            p.topo(['a'], {'a': ['b'], 'b': ['a']})

    def test_dependencies_precede_consumers(self):
        self.assertEqual(p.topo(['a', 'c'], {'a': ['b'], 'b': [], 'c': ['b']}), ['b', 'a', 'c'])

    def test_source_keeps_resources_and_redirects_deps(self):
        source = '''class Jq < Formula
  bottle do
    on_macos do
      sha256 tahoe: "old"
    end
  end
  depends_on "oniguruma"
  uses_from_macos "zlib"
  resource "data" do
    url "https://example.org/data"
    sha256 "keep"
  end
  def install
    puts Formula["oniguruma"].opt_prefix
  end
end
'''
        result = p.transform(source, 'user/intel', {'oniguruma'})
        self.assertNotIn('bottle do', result)
        # Deps de membros são qualificadas: o nome curto resolveria no core,
        # cuja versão diverge do keg publicado e matava a instalação.
        self.assertIn('depends_on "user/intel/oniguruma"', result)
        self.assertIn('Formula["user/intel/oniguruma"]', result)
        self.assertIn('uses_from_macos "zlib"', result)
        self.assertIn('sha256 "keep"', result)

    def test_transform_qualifies_alias_and_normalizes_dep_name(self):
        source = '''class Aom < Formula
  depends_on "pkg-config"
  depends_on "llvm"
  def install
    llvm = deps.map(&:name).find { |dep| dep.match?(/^llvm/) }
    openssl = deps.find { |dep| dep.name.start_with?("openssl@") }.name
  end
end
'''
        result = p.transform(source, 'user/intel', {'pkgconf', 'llvm', 'openssl@4'},
                             lookup={'pkg-config': 'pkgconf'})
        self.assertIn('depends_on "user/intel/pkgconf"', result)
        self.assertIn('depends_on "user/intel/llvm"', result)
        self.assertIn('deps.map { |d| d.name.split("/").last }', result)
        self.assertIn('dep.name.split("/").last.start_with?("openssl@")', result)

    def test_external_tap_rejected(self):
        with self.assertRaises(RuntimeError):
            p.canonical('another/tap/thing')

    def test_transform_removes_no_autobump(self):
        source = ('class Readline < Formula\n'
                  '  no_autobump! because: :incompatible_version_format\n'
                  'end\n')
        self.assertNotIn('no_autobump', p.transform(source, 'user/intel', set()))

    def test_transform_removes_disable_so_preserved_versions_install(self):
        source = ('class Icu4cAT77 < Formula\n'
                  '  disable! date: "2026-10-30", because: :versioned_formula\n'
                  'end\n')
        self.assertNotIn('disable!', p.transform(source, 'user/intel', set()))

    def test_implicit_extractor_dep_maps_to_tap_and_installs_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            (root / 'snapshot.json').write_text(json.dumps({
                'tap': 'user/intel', 'order': ['p7zip', 'imagemagick'], 'tag': 'tahoe-1'}))
            bottle = {'bottle': {'stable': {'files': {'tahoe': {
                'url': 'https://github.com/user/homebrew-intel/releases/download/tahoe-1/x.bottle.tar.gz'}}}}}
            def fake_brew(*args):
                if args == ('--prefix',):
                    return '/usr/local\n'
                if args[0] == 'deps':
                    return 'p7zip\n'
                return json.dumps({'formulae': [bottle]})
            with patch.object(client, '__file__', str(root / 'scripts/install-binary.py')), \
                 patch.object(client.sys, 'argv', ['script', 'install', 'imagemagick']), \
                 patch.object(client.platform, 'system', return_value='Darwin'), \
                 patch.object(client.platform, 'machine', return_value='x86_64'), \
                 patch.object(client.subprocess, 'check_output', return_value='26.7\n'), \
                 patch.object(client, 'brew', side_effect=fake_brew), \
                 patch.object(client.subprocess, 'run') as install:
                client.main()
                installed = [call.args[0][-1] for call in install.call_args_list]
                self.assertEqual(installed, ['user/intel/p7zip', 'user/intel/imagemagick'])

    def test_transform_keeps_reusable_bottle_and_redirects_external_dep(self):
        source = ('class Crush < Formula\n'
                  '  bottle do\n'
                  '    sha256 tahoe: "official"\n'
                  '  end\n'
                  '  depends_on "charmbracelet/tap/mods"\n'
                  'end\n')
        names = {'charmbracelet/tap/mods'}
        result = p.transform(source, 'user/intel', names, keep_bottle=True)
        self.assertIn('bottle do', result)
        self.assertIn('sha256 tahoe: "official"', result)
        self.assertIn('depends_on "user/intel/mods"', result)

    def test_transform_qualifies_short_name_provided_only_by_external_tap(self):
        source = 'class C < Formula\n  depends_on "mods"\nend\n'
        result = p.transform(source, 'user/intel', {'charmbracelet/tap/mods'})
        self.assertIn('depends_on "user/intel/mods"', result)

    def test_strip_bottle_block_removes_only_the_bottle(self):
        source = ('class P < Formula\n'
                  '  url "https://example.org/p.tar.gz"\n'
                  '  bottle do\n'
                  '    root_url "https://github.com/u/homebrew-intel/releases/download/tahoe-bottles"\n'
                  '    sha256 tahoe: "abc"\n'
                  '  end\n'
                  '  depends_on "openssl@3"\n'
                  'end\n')
        stripped = p.strip_bottle_block(source)
        self.assertNotIn('bottle do', stripped)
        self.assertNotIn('sha256 tahoe', stripped)
        self.assertIn('url "https://example.org/p.tar.gz"', stripped)
        self.assertIn('depends_on "openssl@3"', stripped)
        # Sem bloco bottle (ou bloco que não casa com o formato padrão) é no-op.
        self.assertEqual(p.strip_bottle_block(stripped), stripped)
        weird = 'class W < Formula\n    bottle do\n    end\nend\n'
        self.assertIn('bottle do', p.strip_bottle_block(weird))

    def test_canonical_allows_members_of_external_source_taps_only(self):
        self.assertEqual(p.canonical('anomalyco/tap/opencode', {'anomalyco/tap'}),
                         'anomalyco/tap/opencode')
        with self.assertRaises(RuntimeError):
            p.canonical('anomalyco/tap/opencode')
        with self.assertRaises(RuntimeError):
            p.canonical('anomalyco/tap/opencode', {'other/tap'})

    def test_scan_adds_external_tap_formula_with_full_package_name(self):
        installed = {'name': 'crush', 'tap': 'charmbracelet/tap',
                     'installed': [{'version': '0.1'}]}
        upstream = {'name': 'crush', 'full_name': 'charmbracelet/tap/crush',
                    'urls': {'stable': {'url': 'https://example.org/crush.tar.gz'}},
                    'bottle': {'stable': {'files': {}}}}
        row = sync.classify(installed, upstream)
        self.assertTrue(row['candidate'])
        self.assertEqual(row['package'], 'charmbracelet/tap/crush')
        upstream['full_name'] = 'charmbracelet/tap/renamed'
        self.assertFalse(sync.classify(installed, upstream)['candidate'])

    def test_client_installs_reused_bottle_without_release_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            (root / 'snapshot.json').write_text(json.dumps({
                'tap': 'user/intel', 'order': ['jq'], 'tag': 'tahoe-1',
                'reused': ['jq']}))
            bottle = {'bottle': {'stable': {'files': {'sequoia': {
                'url': 'https://ghcr.io/v2/homebrew/core/jq/blobs/sha256:x'}}}}}
            def fake_brew(*args):
                if args == ('--prefix',):
                    return '/usr/local\n'
                if args[0] == 'deps':
                    return ''
                return json.dumps({'formulae': [bottle]})
            with patch.object(client, '__file__', str(root / 'scripts/install-binary.py')), \
                 patch.object(client.sys, 'argv', ['script', 'install', 'jq']), \
                 patch.object(client.platform, 'system', return_value='Darwin'), \
                 patch.object(client.platform, 'machine', return_value='x86_64'), \
                 patch.object(client.subprocess, 'check_output', return_value='26.7\n'), \
                 patch.object(client, 'brew', side_effect=fake_brew), \
                 patch.object(client.subprocess, 'run') as install:
                client.main()
                installed = [call.args[0][-1] for call in install.call_args_list]
                self.assertEqual(installed, ['user/intel/jq'])

    def test_member_fp_cascades_through_dependents(self):
        order = ['a', 'b', 'c']
        graph = {'a': [], 'b': ['a'], 'c': ['b']}
        owner = {'a': 'a', 'b': 'b', 'c': 'c'}
        base = p.member_fps(order, graph, {k: 'src-' + k for k in order}, owner)
        changed = p.member_fps(order, graph,
                               {'a': 'src-a2', 'b': 'src-b', 'c': 'src-c'}, owner)
        self.assertEqual(base['a'] != changed['a'], True)
        self.assertEqual(base['b'] != changed['b'], True)
        self.assertEqual(base['c'] != changed['c'], True)

    def test_member_fp_dropped_member_inherits_owner_fp(self):
        # Membro externo descartado resolve para o dono core mesmo vindo antes.
        order = ['x/t/mods', 'consumer', 'mods']
        graph = {'x/t/mods': [], 'consumer': ['x/t/mods'], 'mods': []}
        file_owner = {'mods': 'mods', 'consumer': 'consumer'}
        normalized = {'x/t/mods': 'ext-src', 'mods': 'core-src',
                      'consumer': 'consumer-src'}
        fps = p.member_fps(order, graph, normalized, file_owner)
        self.assertEqual(fps['x/t/mods'], fps['mods'])
        # A fonte do membro descartado não influencia dependentes: só a do dono.
        other = p.member_fps(order, graph,
                             {**normalized, 'x/t/mods': 'ext-src-2'}, file_owner)
        self.assertEqual(fps['consumer'], other['consumer'])

    def test_dead_tap_keeps_published_member_and_skips_unpublished(self):
        # Tap de origem sumiu: membro já publicado segue congelado a partir do
        # .rb local; membro nunca publicado sai do plano em vez de matar o plan.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Formula').mkdir()
            (root / 'Formula' / 'opsy.rb').write_text('class Opsy < Formula\nend\n')

            def info(name):
                if name.endswith(('opsy', 'never')):
                    raise p.subprocess.CalledProcessError(1, 'brew')
                return {'full_name': 'jq', 'bottle': {}, 'aliases': [], 'oldnames': []}

            with patch.object(p, 'ROOT', root), patch.object(p, 'TAP_ROOT', root), \
                 patch.object(p, 'formula_info', side_effect=info), \
                 patch.object(p, 'deps', return_value=[]), \
                 patch.object(p, 'run', return_value='class Jq < Formula\nend\n'):
                graph, sources, reusable, aux = p.build_graph(
                    ['jq', 'datolabs-io/opsy/opsy', 'gone/tap/never'],
                    {'datolabs-io/opsy', 'gone/tap'})
            self.assertEqual(aux['frozen'], ['datolabs-io/opsy/opsy'])
            self.assertEqual(aux['skipped'], ['gone/tap/never'])
            self.assertIn('Opsy', sources['datolabs-io/opsy/opsy'])
            self.assertEqual(graph['datolabs-io/opsy/opsy'], [])
            self.assertTrue(reusable['datolabs-io/opsy/opsy'])
            self.assertNotIn('gone/tap/never', graph)

    def test_arm64_only_formula_detected_from_source(self):
        # openjdk 27 declara depends_on arch: :arm64 e o info JSON não expõe o
        # requisito; a detecção pela fonte tira a fórmula do plano Intel.
        with patch.object(p, 'formula_info',
                          return_value={'full_name': 'openjdk', 'bottle': {},
                                        'aliases': [], 'oldnames': []}), \
             patch.object(p, 'deps', return_value=[]), \
             patch.object(p, 'run', return_value=(
                 'class Openjdk < Formula\n  on_macos do\n'
                 '    depends_on arch: :arm64\n  end\nend\n')):
            graph, sources, reusable, aux = p.build_graph(['openjdk'], set())
        self.assertEqual(aux['arch_skipped'], ['openjdk'])

    def test_local_patch_block_injected_once(self):
        # Correções nossas (Patches/<short>/*.diff) entram no tap gerado sem
        # duplicar quando a fórmula já referencia o arquivo.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Patches' / 'folly').mkdir(parents=True)
            (root / 'Patches' / 'folly' / 'fix.diff').write_text('diff')
            source = 'class Folly < Formula\n  url "x"\nend\n'
            with patch.object(p, 'ROOT', root):
                once = p.add_local_patches({'folly': source}, 'italoag/intel')['folly']
                twice = p.add_local_patches({'folly': once}, 'italoag/intel')['folly']
            self.assertIn('Patches/folly/fix.diff', once)
            self.assertEqual(once.count('patch do'), 1)
            self.assertEqual(twice.count('patch do'), 1)

    def test_extra_deps_injected_after_last_depends_on(self):
        # p11-kit linka libintl do gettext sem declarar: extra-deps.txt injeta
        # o depends_on qualificado após o último; se upstream declarar, vira no-op.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Patches' / 'p11-kit').mkdir(parents=True)
            (root / 'Patches' / 'p11-kit' / 'extra-deps.txt').write_text('gettext\n')
            source = ('class P11Kit < Formula\n  url "x"\n'
                      '  depends_on "italoag/intel/libtasn1"\n'
                      '  def install\n  end\nend\n')
            with patch.object(p, 'ROOT', root):
                out = p.add_local_patches({'p11-kit': source}, 'italoag/intel')['p11-kit']
            self.assertIn('depends_on "italoag/intel/gettext"', out)
            dep_lines = [l for l in out.splitlines() if 'depends_on' in l]
            self.assertEqual(dep_lines[-1], '  depends_on "italoag/intel/gettext"')
            again = p.add_local_patches.__wrapped__ if 0 else None
            with patch.object(p, 'ROOT', root):
                twice = p.add_local_patches({'p11-kit': out}, 'italoag/intel')['p11-kit']
            self.assertEqual(twice.count('depends_on "italoag/intel/gettext"'), 1)

    def test_extra_deps_enter_graph_for_cascade(self):
        # A aresta no grafo é o que invalida o fp: sem ela, bump do gettext
        # não reconstruiria o p11-kit e o bottle quebraria em silêncio.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Patches' / 'p11-kit').mkdir(parents=True)
            (root / 'Patches' / 'p11-kit' / 'extra-deps.txt').write_text('gettext\n')
            def info_by_name(ref):
                short = ref.split('/')[-1]
                return {'full_name': short, 'bottle': {}, 'aliases': [], 'oldnames': []}
            with patch.object(p, 'ROOT', root), \
                 patch.object(p, 'formula_info', side_effect=info_by_name), \
                 patch.object(p, 'deps', return_value=[]), \
                 patch.object(p, 'run', return_value='class P11Kit < Formula\nend\n'):
                graph, *_ = p.build_graph(['p11-kit'], set())
        self.assertEqual(graph['p11-kit'], ['gettext'])

    def test_dep_substitution_rewrites_broken_upstream_dep(self):
        # openjdk virou arm64-only no jdk27: dep-substitutions.json redireciona
        # para o LTS versionado que compila em Intel, no grafo e na fórmula.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'dep-substitutions.json').write_text('{"openjdk": "openjdk@25"}')
            with patch.object(p, 'ROOT', root):
                out = p.transform('class Gradle < Formula\n  depends_on "openjdk"\nend\n',
                                  'italoag/intel', {'gradle', 'openjdk@25'}, False, {})
            self.assertIn('depends_on "italoag/intel/openjdk@25"', out)
            self.assertNotIn('"openjdk"', out)

    def test_dep_substitution_enters_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'dep-substitutions.json').write_text('{"openjdk": "openjdk@25"}')
            def info_by_name(ref):
                short = ref.split('/')[-1]
                return {'full_name': short, 'bottle': {}, 'aliases': [], 'oldnames': []}
            def deps_by_name(ref, annotate=False):
                return ['openjdk'] if ref.endswith('gradle') else []
            with patch.object(p, 'ROOT', root), \
                 patch.object(p, 'formula_info', side_effect=info_by_name), \
                 patch.object(p, 'deps', side_effect=deps_by_name), \
                 patch.object(p, 'run', return_value='class Gradle < Formula\nend\n'):
                graph, *_ = p.build_graph(['gradle'], set())
        self.assertEqual(graph['gradle'], ['openjdk@25'])

    def test_heavy_deps_are_recognized_and_prioritized(self):
        self.assertTrue(p.heavy('llvm@21'))
        self.assertFalse(p.heavy('gonzo'))
        self.assertFalse(p.heavy('rustscan'))
        graph = {'llvm': [], 'jq': [], 'rust': ['llvm']}
        shards = p.prioritize([['jq', 'llvm', 'rust']], graph,
                              {'llvm', 'rust'})
        # Pesados primeiro, com llvm (dep do rust) antes do rust.
        self.assertEqual(shards[0], ['llvm', 'rust', 'jq'])

    def test_partition_clusters_transitive_heavy_dependents(self):
        # fish depende do llvm via libssh2; a afinidade por dep direta não vê
        # isso — os ancestrais pesados transitivos mantêm a cadeia no shard.
        graph = {'fish': ['libssh2'], 'libssh2': ['llvm'], 'llvm': [],
                 'jq': []}
        order = p.topo(['fish', 'jq'], graph)
        self.assertEqual(p.heavy_ancestors(order, graph)['fish'], {'llvm'})
        shards = p.partition(order, graph, {'llvm', 'rust'}, 2)
        llvm_shard = next(i for i, s in enumerate(shards) if 'llvm' in s)
        self.assertIn('fish', shards[llvm_shard])

    def test_partition_covers_members_and_clusters_deps(self):
        order = ['m4', 'autoconf', 'wget', 'jq']
        graph = {'m4': [], 'autoconf': ['m4'], 'wget': [], 'jq': ['oniguruma'],
                 'oniguruma': []}
        order = ['m4', 'oniguruma', 'autoconf', 'wget', 'jq']
        shards = p.partition(order, graph, {'autoconf', 'wget', 'jq'}, 2)
        flat = [n for shard in shards for n in shard]
        self.assertEqual(sorted(flat), sorted(order))
        autoconf_shard = next(i for i, s in enumerate(shards) if 'autoconf' in s)
        self.assertIn('m4', shards[autoconf_shard])

    def test_client_missing_dependency_bottle_never_installs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            (root / 'snapshot.json').write_text(json.dumps({
                'tap': 'user/intel', 'order': ['jq', 'dep'], 'tag': 'tahoe-1'}))
            def fake_brew(*args):
                if args == ('--prefix',):
                    return '/usr/local\n'
                if args[0] == 'deps':
                    return 'user/intel/dep\n'
                return json.dumps({'formulae': [{'bottle': {'stable': {'files': {}}}}]})
            with patch.object(client, '__file__', str(root / 'scripts/install-binary.py')), \
                 patch.object(client.sys, 'argv', ['script', 'install', 'jq']), \
                 patch.object(client.platform, 'system', return_value='Darwin'), \
                 patch.object(client.platform, 'machine', return_value='x86_64'), \
                 patch.object(client.subprocess, 'check_output', return_value='26.7\n'), \
                 patch.object(client, 'brew', side_effect=fake_brew), \
                 patch.object(client.subprocess, 'run') as install:
                with self.assertRaisesRegex(SystemExit, 'Bottle do snapshot ausente'):
                    client.main()
                install.assert_not_called()


Z3_SOURCE = '''class Z3 < Formula
  desc "High-performance theorem prover"
  url "https://github.com/Z3Prover/z3/archive/refs/tags/z3-5.4.1.tar.gz"
  sha256 "abc"
  bottle do
    root_url "https://github.com/u/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "89a6f824"
  end
end
'''


class CiUnbuildableAdoptionTests(unittest.TestCase):
    def test_adoptable_ci_unbuildable_validates_version_and_integrity(self):
        # llvm não cabe no CI: o shard adota o bottle já publicado quando ele é
        # da versão corrente. A fonte normalizada do shard não tem bloco bottle,
        # então a validação é por nome derivado da versão; bump upstream (23.1.6
        # -> 23.2) ou asset ausente/corrompido bloqueiam a adoção.
        source = ('class Llvm < Formula\n'
                  '  stable do\n'
                  '    url "https://github.com/llvm/llvm-project/releases/download/llvmorg-23.1.6/llvm-project-23.1.6.src.tar.xz"\n'
                  '  end\n'
                  'end\n')
        asset = 'llvm-23.1.6.tahoe.bottle.tar.gz'
        done = {'llvm': {'fp': 'x', 'asset': asset}}
        assets = [{'name': asset, 'digest': 'sha256:' + 'a' * 64}]
        with tempfile.TemporaryDirectory() as tmp:
            tap = Path(tmp)
            (tap / 'Formula').mkdir()
            rb = tap / 'Formula' / 'llvm.rb'
            rb.write_text(source)
            with patch.object(p, 'TAP_ROOT', tap):
                self.assertEqual(
                    p.adoptable_ci_unbuildable('llvm', done, {asset}, assets), asset)
                # bump de versão: o asset 23.1.6 não serve para a 23.2
                rb.write_text(source.replace('23.1.6', '23.2.0'))
                self.assertIsNone(
                    p.adoptable_ci_unbuildable('llvm', done, {asset}, assets))
                rb.write_text(source)
                # asset removido do release
                self.assertIsNone(
                    p.adoptable_ci_unbuildable('llvm', done, set(), assets))
                # digest divergente do sha da fonte promovida (cenário openjpeg)
                promoted = source.replace('end\nend\n',
                    'end\n  bottle do\n'
                    '    sha256 cellar: :any, tahoe: "' + 'b' * 64 + '"\n'
                    '  end\nend\n', 1)
                rb.write_text(promoted)
                self.assertIsNone(
                    p.adoptable_ci_unbuildable('llvm', done, {asset}, assets))
                # sha da fonte igual ao digest: adota
                promoted_ok = promoted.replace('b' * 64, 'a' * 64)
                rb.write_text(promoted_ok)
                self.assertEqual(
                    p.adoptable_ci_unbuildable('llvm', done, {asset}, assets), asset)


class BottleReferenceTests(unittest.TestCase):
    def test_formula_version_from_explicit_and_url(self):
        self.assertEqual(p.formula_version(Z3_SOURCE), '5.4.1')
        explicit = 'class P < Formula\n  version "2.3"\n  url "https://e.org/p.tgz"\nend\n'
        self.assertEqual(p.formula_version(explicit), '2.3')
        self.assertIsNone(p.formula_version('class N < Formula\n  head "x"\nend\n'))

    def test_bottle_block_missing_detects_version_drift(self):
        # Bloco sem url deriva o nome da versão atual: graft de um bloco antigo
        # sobre a fonte nova aponta para um asset que não existe (404 do z3).
        self.assertEqual(p.bottle_assets(Z3_SOURCE, 'z3'),
                         {'z3-5.4.1.tahoe.bottle.tar.gz',
                          'z3-5.4.1.all.bottle.tar.gz'})
        self.assertTrue(p.bottle_block_missing(
            Z3_SOURCE, 'z3', {'z3-5.4.0.tahoe.bottle.tar.gz'}))
        self.assertFalse(p.bottle_block_missing(
            Z3_SOURCE, 'z3', {'z3-5.4.1.tahoe.bottle.tar.gz'}))
        self.assertFalse(p.bottle_block_missing(
            'class N < Formula\n  url "https://e.org/n.tgz"\nend\n', 'n', set()))

    def test_bottle_block_with_revision_matches_revisioned_asset(self):
        # libgit2 1.9.7 com revision 2 publica libgit2-1.9.7_2: omitir a
        # revisão fazia um bloco válido parecer órfão e o publish o removia.
        source = ('class Libgit2 < Formula\n'
                  '  url "https://e.org/libgit2/v1.9.7.tar.gz"\n'
                  '  revision 2\n'
                  '  bottle do\n'
                  '    root_url "https://github.com/u/homebrew-intel/releases/download/tahoe-bottles"\n'
                  '    sha256 tahoe: "abc"\n'
                  '  end\nend\n')
        self.assertIn('libgit2-1.9.7_2.tahoe.bottle.tar.gz',
                      p.bottle_assets(source, 'libgit2'))
        self.assertFalse(p.bottle_block_missing(
            source, 'libgit2', {'libgit2-1.9.7_2.tahoe.bottle.tar.gz'}))

    def test_explicit_bottle_url_is_validated_by_basename(self):
        source = ('class P < Formula\n  url "https://e.org/p-1.0.tar.gz"\n'
                  '  bottle do\n'
                  '    root_url "https://github.com/u/homebrew-intel/releases/download/tahoe-bottles"\n'
                  '    url "https://github.com/u/homebrew-intel/releases/download/tahoe-bottles/p-1.0.tahoe.bottle.tar.gz"\n'
                  '  end\nend\n')
        self.assertEqual(p.bottle_assets(source, 'p'),
                         {'p-1.0.tahoe.bottle.tar.gz'})
        self.assertTrue(p.bottle_block_missing(source, 'p', {'other.tar.gz'}))
        self.assertFalse(p.bottle_block_missing(
            source, 'p', {'p-1.0.tahoe.bottle.tar.gz'}))

    def test_upstream_bottle_is_never_considered_missing(self):
        # Fórmula reutilizada mantém o bottle do mantenedor (ghcr.io): ele não
        # é asset do nosso release e validá-lo reprovaria todo pour.
        source = ('class P < Formula\n  url "https://e.org/p-1.0.tar.gz"\n'
                  '  bottle do\n    sha256 cellar: :any, tahoe: "abc"\n  end\nend\n')
        self.assertFalse(p.bottle_block_missing(source, 'p', set()))


class SingleOwnerBuildTests(unittest.TestCase):
    """Cada fórmula do build_set é compilada por um único shard."""

    def run_install(self, published, build_set=('z3',), installed='',
                    upgrade_outdated=False, stable=True):
        def fake_run(*args, **kwargs):
            return installed if args[1] == 'list' else 'u/intel/z3\n'
        with patch.object(p, 'run', side_effect=fake_run), \
             patch.object(p, 'stable_version_installed', return_value=stable), \
             patch.object(p, 'brew_install') as install, \
             patch.object(p, 'wait_for_publish', return_value=published) as wait:
            try:
                p.install_missing_deps('u/intel/target', 'u/intel', {},
                                       {'id': 1}, set(build_set),
                                       upgrade_outdated=upgrade_outdated)
            except p.Deferred as dep:
                return ('deferred', str(dep)), install, wait
        return 'ok', install, wait

    def test_dependency_of_another_shard_is_deferred_not_compiled(self):
        # z3 está no build_set e ainda não foi publicado: nenhum shard pode
        # compilá-lo por conta própria (era o que duplicava o build em dois).
        outcome, install, wait = self.run_install(published=False)
        self.assertEqual(outcome, ('deferred', 'z3 ainda não publicada'))
        install.assert_not_called()
        wait.assert_called_once()

    def test_dependency_is_poured_once_the_owner_published(self):
        outcome, install, wait = self.run_install(published=True)
        self.assertEqual(outcome, 'ok')
        wait.assert_called_once()
        install.assert_called_once_with('--force-bottle', '--ignore-dependencies',
                                        'u/intel/z3')

    def test_dependency_install_failure_never_falls_back_to_source_build(self):
        # Se o bottle não despeja, a dep fica para a próxima run. O fallback
        # antigo removia o bloco e compilava llvm/openssl em todos os shards.
        def fake_run(*args, **kwargs):
            return '' if args[1] == 'list' else 'u/intel/z3\n'
        error = subprocess.CalledProcessError(1, ['brew', 'install'])
        with patch.object(p, 'run', side_effect=fake_run), \
             patch.object(p, 'brew_install', side_effect=error) as install, \
             patch.object(p, 'wait_for_publish', return_value=True):
            with self.assertRaisesRegex(p.Deferred, 'não despejou'):
                p.install_missing_deps('u/intel/target', 'u/intel', {},
                                       {'id': 1}, {'z3'})
        install.assert_called_once_with('--force-bottle', '--ignore-dependencies',
                                        'u/intel/z3')

    def test_already_installed_dependency_is_not_touched(self):
        outcome, install, wait = self.run_install(published=False,
                                                  installed='z3\n')
        self.assertEqual(outcome, 'ok')
        install.assert_not_called()
        wait.assert_not_called()

    def test_outdated_local_dependency_is_upgraded_from_bottle(self):
        # A máquina local pode ter python@3.15 3.15.2 quando a fórmula já está
        # em 3.15.3: pular como "instalado" deixaria o llvm adiado para sempre.
        outcome, install, wait = self.run_install(
            published=True, installed='z3\n', upgrade_outdated=True,
            stable=False)
        self.assertEqual(outcome, 'ok')
        wait.assert_called_once()
        install.assert_called_once_with('--force-bottle', 'u/intel/z3',
                                        cmd='upgrade')

    def test_dependency_outside_the_build_set_is_installed(self):
        outcome, install, wait = self.run_install(published=False, build_set=())
        self.assertEqual(outcome, 'ok')
        wait.assert_not_called()
        install.assert_called_once_with('--force-bottle', '--ignore-dependencies',
                                        'u/intel/z3')

    def test_dependency_without_bottle_defers_instead_of_failing(self):
        # --build-bottle recusa o install quando a dep não tem bottle (o caso
        # llhttp/z3/llvm): adiar preserva a run em vez de marcá-la como falha.
        with tempfile.TemporaryDirectory() as tmp:
            formula_dir = Path(tmp) / 'Formula'
            formula_dir.mkdir()
            (formula_dir / 'z3.rb').write_text(
                'class Z3 < Formula\n  url "x"\nend\n')
            (formula_dir / 'openssl.rb').write_text(
                'class Openssl < Formula\n  url "x"\n  bottle do\n  end\nend\n')
            deps = 'italoag/intel/z3\nitaloag/intel/openssl\nhomebrew/core/jq\n'
            with patch.object(p, 'TAP_ROOT', Path(tmp)), \
                 patch.object(p, 'run', return_value=deps), \
                 patch.object(p, 'stable_version_installed', return_value=False):
                self.assertEqual(
                    p.missing_bottles('italoag/intel/x', 'italoag/intel'), ['z3'])

    def test_dependency_installed_at_formula_version_is_not_missing(self):
        # Keg na versão da fórmula: o brew a considera satisfeita e pula antes
        # de validar o --build-bottle. Versão antiga continuaria faltante.
        with tempfile.TemporaryDirectory() as tmp:
            formula_dir = Path(tmp) / 'Formula'
            formula_dir.mkdir()
            (formula_dir / 'llvm.rb').write_text(
                'class Llvm < Formula\n  url "x"\nend\n')
            with patch.object(p, 'TAP_ROOT', Path(tmp)), \
                 patch.object(p, 'run', return_value='italoag/intel/llvm\n'), \
                 patch.object(p, 'stable_version_installed',
                              side_effect=lambda dep: dep.endswith('/llvm')):
                self.assertEqual(
                    p.missing_bottles('italoag/intel/rust', 'italoag/intel'), [])

    def test_link_retry_matches_keg_with_revision(self):
        # texinfo 7.3 com revision 1 instala o keg como "7.3_1": comparar só
        # com versions.stable nunca casa e o retry de link não acontece.
        info = {'versions': {'stable': '7.3'}, 'revision': 1,
                'installed': [{'version': '7.3_1'}]}
        with patch.object(p, 'formula_info', return_value=info):
            self.assertTrue(p.stable_version_installed('u/intel/texinfo'))
        info['installed'] = [{'version': '7.3'}]
        with patch.object(p, 'formula_info', return_value=info):
            self.assertTrue(p.stable_version_installed('u/intel/texinfo'))
        info['installed'] = [{'version': '7.2'}]
        with patch.object(p, 'formula_info', return_value=info):
            self.assertFalse(p.stable_version_installed('u/intel/texinfo'))

    def test_build_tool_bump_does_not_invalidate_dependents(self):
        # pkgconf/cmake entram como dep de quase tudo mas não mudam o binário:
        # contá-los no fp fazia um bump de patch invalidar 160 fórmulas,
        # inclusive o llvm, que não cabe nas 6h do job.
        order = ['pkgconf', 'jq']
        graph = {'pkgconf': [], 'jq': ['pkgconf']}
        owner = {'pkgconf': 'pkgconf', 'jq': 'jq'}
        base = p.member_fps(order, graph, {'pkgconf': 'p1', 'jq': 'j1'}, owner)
        bumped = p.member_fps(order, graph, {'pkgconf': 'p2', 'jq': 'j1'}, owner)
        self.assertEqual(base['jq'], bumped['jq'])
        # Dep de runtime continua invalidando em cascata.
        runtime = {'openssl': [], 'jq': ['openssl']}
        owner2 = {'openssl': 'openssl', 'jq': 'jq'}
        a = p.member_fps(['openssl', 'jq'], runtime,
                         {'openssl': 'o1', 'jq': 'j1'}, owner2)
        b = p.member_fps(['openssl', 'jq'], runtime,
                         {'openssl': 'o2', 'jq': 'j1'}, owner2)
        self.assertNotEqual(a['jq'], b['jq'])

    def test_annotated_build_and_test_deps_stay_out_of_runtime_graph(self):
        # rust/asciidoctor são necessários para compilar/testar ripgrep, mas o
        # binário instalado linka só em pcre2; o fp não pode cascatear neles.
        def info_by_name(ref):
            short = ref.split('/')[-1]
            return {'full_name': short, 'bottle': {}, 'aliases': [], 'oldnames': []}
        values = {
            'homebrew/core/ripgrep': ['pcre2', 'rust [build]',
                                      'asciidoctor [test]'],
        }
        def deps_by_name(ref, annotate=False):
            return values.get(ref, [])
        with patch.object(p, 'formula_info', side_effect=info_by_name),              patch.object(p, 'deps', side_effect=deps_by_name),              patch.object(p, 'run', return_value='class Ripgrep < Formula\nend\n'):
            graph, sources, reusable, aux = p.build_graph(['ripgrep'], set())
        self.assertEqual(graph['ripgrep'], ['pcre2', 'rust', 'asciidoctor'])
        self.assertEqual(aux['runtime_graph']['ripgrep'], ['pcre2'])
        self.assertEqual(aux['test_graph']['ripgrep'], ['asciidoctor'])

    def test_validation_closure_omits_build_toolchain_but_keeps_test_tools(self):
        runtime = {
            'git-delta': ['libgit2@1.9', 'oniguruma'],
            'libgit2@1.9': ['openssl@4'],
            'rust': ['llvm'],
        }
        test = {'git-delta': ['shellcheck']}
        deps = p.validation_dep_names('git-delta', runtime, test)
        self.assertEqual(set(deps),
                         {'libgit2@1.9', 'oniguruma', 'openssl@4', 'shellcheck'})
        self.assertNotIn('rust', deps)
        self.assertNotIn('llvm', deps)
        without_test = p.validation_dep_names('git-delta', runtime, test,
                                              include_test=False)
        self.assertNotIn('shellcheck', without_test)

    def test_adoption_installs_runtime_and_test_deps_before_full_build_deps(self):
        runtime = {'node': ['openssl@4'], 'openssl@4': ['ca-certificates'],
                   'rust': ['llvm']}
        test = {'node': ['testtool']}
        fps = {'node': 'fp-node', 'openssl@4': 'fp-ossl',
               'ca-certificates': 'fp-ca'}
        with patch.object(p, 'adopt_bottles'), \
             patch.object(p, 'formula_info', return_value={'installed': []}), \
             patch.object(p, 'has_test_block', return_value=True), \
             patch.object(p, 'install_missing_deps') as install_deps, \
             patch.object(p, 'try_adopt_published_bottle', return_value=True) as adopt, \
             patch.object(p, 'missing_bottles') as missing:
            p.process_member(
                'node', 0, 'u/intel', 'u/intel/node', 'node', {'node'},
                {'node': False}, {'id': 1}, {}, {'node': 0}, 'root', fps,
                done={'node': {'fp': 'fp-antigo', 'asset': 'node-old.bottle.tar.gz'}},
                runtime_graph=runtime, test_graph=test)
        install_deps.assert_called_once()
        kwargs = install_deps.call_args.kwargs
        self.assertEqual(set(kwargs['dep_names']),
                         {'openssl@4', 'ca-certificates', 'testtool'})
        self.assertNotIn('rust', kwargs['dep_names'])
        self.assertNotIn('llvm', kwargs['dep_names'])
        adopt.assert_called_once()
        missing.assert_not_called()

    def test_split_annotated_dep_accepts_multiple_tag_suffixes(self):
        self.assertEqual(p.split_annotated_dep('python@3.15 [build] [test]'),
                         ('python@3.15', {'build', 'test'}))
        self.assertEqual(p.split_annotated_dep('rust [build]'),
                         ('rust', {'build'}))
        self.assertEqual(p.split_annotated_dep('openssl@4'),
                         ('openssl@4', set()))

    def test_build_only_chain_does_not_invalidate_dependent_fp(self):
        # Caso real: rust linka llvm, mas node usa rust apenas no build. Um
        # bump de llvm muda o fp do rust, não o do node.
        order = ['llvm', 'rust', 'node']
        graph = {'llvm': [], 'rust': ['llvm'], 'node': ['rust']}
        runtime = {'llvm': [], 'rust': ['llvm'], 'node': []}
        owner = {name: name for name in order}
        base_sources = {'llvm': 'llvm-old', 'rust': 'rust-src', 'node': 'node-src'}
        bumped_sources = {**base_sources, 'llvm': 'llvm-new'}
        base = p.member_fps(order, graph, base_sources, owner,
                            runtime_graph=runtime)
        bumped = p.member_fps(order, graph, bumped_sources, owner,
                              runtime_graph=runtime)
        self.assertNotEqual(base['rust'], bumped['rust'])
        self.assertEqual(base['node'], bumped['node'])

    def test_migration_certifies_dependent_when_only_build_chain_changed(self):
        # O fp antigo do node foi calculado com rust/llvm antigos. Como rust é
        # build-only para node e a dep runtime openssl continua válida, a prova
        # de hash legado pode reendereçar o checkpoint sem recompilar.
        order = ['llvm', 'openssl', 'rust', 'node']
        graph = {'llvm': [], 'openssl': [], 'rust': ['llvm'],
                 'node': ['rust', 'openssl']}
        runtime = {'llvm': [], 'openssl': [], 'rust': ['llvm'],
                   'node': ['openssl']}
        owner = {name: name for name in order}
        old_sources = {'llvm': 'llvm-old', 'openssl': 'openssl-src',
                       'rust': 'rust-src', 'node': 'node-src'}
        current_sources = {**old_sources, 'llvm': 'llvm-new'}
        old_fp = p.member_fps(order, graph, old_sources, owner)
        current_fp = p.member_fps(order, graph, current_sources, owner,
                                  runtime_graph=runtime)
        table = {name: {'fp': old_fp[name]} for name in order}
        safe = p.migration_safe_fps(
            order, graph, runtime, current_sources, current_sources,
            current_sources, owner, {}, current_fp,
            [('manifest.json', table)])
        self.assertIn(old_fp['node'], safe['node'])
        self.assertNotIn(old_fp['rust'], safe.get('rust', ()))
        self.assertIn(old_fp['openssl'], safe['openssl'])

    def test_migration_rejects_dependent_when_runtime_dep_changed(self):
        # Mesma reconstrução de hash, mas openssl (runtime de node) mudou:
        # certificar herdaria ABI potencialmente errada, então rebuilda.
        order = ['openssl', 'node']
        graph = {'openssl': [], 'node': ['openssl']}
        runtime = graph
        owner = {name: name for name in order}
        old_sources = {'openssl': 'openssl-old', 'node': 'node-src'}
        current_sources = {'openssl': 'openssl-new', 'node': 'node-src'}
        old_fp = p.member_fps(order, graph, old_sources, owner)
        current_fp = p.member_fps(order, graph, current_sources, owner,
                                  runtime_graph=runtime)
        table = {name: {'fp': old_fp[name]} for name in order}
        safe = p.migration_safe_fps(
            order, graph, runtime, current_sources, current_sources,
            current_sources, owner, {}, current_fp,
            [('manifest.json', table)])
        self.assertNotIn(old_fp['node'], safe.get('node', ()))
        self.assertNotIn(old_fp['openssl'], safe.get('openssl', ()))

    def test_migration_uses_the_valid_runtime_checkpoint_not_just_any(self):
        # openssl tem um checkpoint velho (com o qual node foi construído) e um
        # novo válido. A presença do novo não certifica o artefato antigo: o
        # hash do node referencia exatamente o checkpoint velho.
        order = ['openssl', 'node']
        graph = {'openssl': [], 'node': ['openssl']}
        runtime = graph
        owner = {name: name for name in order}
        old_sources = {'openssl': 'openssl-old', 'node': 'node-src'}
        current_sources = {'openssl': 'openssl-new', 'node': 'node-src'}
        old_fp = p.member_fps(order, graph, old_sources, owner)
        legacy_now = p.member_fps(order, graph, current_sources, owner)
        current_fp = p.member_fps(order, graph, current_sources, owner,
                                  runtime_graph=runtime)
        table = {
            # O checkpoint novo prova que existe UM openssl válido, mas não foi
            # com ele que este node antigo foi construído.
            'openssl': {'fp': legacy_now['openssl']},
            'node': {'fp': old_fp['node']},
        }
        # O checkpoint velho aparece em um fragmento antigo e poderia completar
        # a combinação de hash se a busca não filtrasse deps runtime.
        tables = [('manifest.json', table),
                  ('manifest-0.json', {'openssl': {'fp': old_fp['openssl']}})]
        safe = p.migration_safe_fps(
            order, graph, runtime, current_sources, current_sources,
            current_sources, owner, {}, current_fp, tables)
        self.assertNotIn(old_fp['node'], safe.get('node', ()))

    def write_bottle_formula(self, archive, short, formula, receipt=None):
        payload = formula.encode()
        with tarfile.open(archive, 'w:gz') as tar:
            member = tarfile.TarInfo(f'{short}/1.0/.brew/{short}.rb')
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))
            if receipt is not None:
                encoded = json.dumps(receipt).encode()
                member = tarfile.TarInfo(f'{short}/1.0/INSTALL_RECEIPT.json')
                member.size = len(encoded)
                tar.addfile(member, io.BytesIO(encoded))

    def test_embedded_bottle_formula_extracts_the_build_time_source(self):
        formula = 'class Ripgrep < Formula\n  url "https://e.org/rg.tar.gz"\nend\n'
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'ripgrep.tar.gz'
            self.write_bottle_formula(archive, 'ripgrep', formula)
            self.assertEqual(p.embedded_bottle_formula(archive, 'ripgrep'),
                             formula)
            self.assertIsNone(p.embedded_bottle_formula(archive, 'ausente'))

    def test_external_patch_evidence_accepts_unchanged_patch_from_receipt(self):
        formula = ('class X < Formula\n'
                   '  patch do\n'
                   '    file "Patches/x/fix.diff"\n'
                   '  end\n'
                   'end\n')
        receipt = {'source': {'tap_git_head': 'a' * 40}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'x.tar.gz'
            self.write_bottle_formula(archive, 'x', formula, receipt=receipt)
            patch_file = root / 'tap' / 'Patches' / 'x' / 'fix.diff'
            patch_file.parent.mkdir(parents=True)
            patch_file.write_bytes(b'patch-atual')
            with patch.object(p, 'TAP_ROOT', root / 'tap'), \
                 patch.object(p.subprocess, 'check_call', return_value=None), \
                 patch.object(p, 'git_file_at_commit', return_value=b'patch-atual'):
                self.assertTrue(p.external_patch_contents_unchanged(formula, archive))
            with patch.object(p, 'TAP_ROOT', root / 'tap'), \
                 patch.object(p.subprocess, 'check_call', return_value=None), \
                 patch.object(p, 'git_file_at_commit', return_value=b'patch-velho'):
                self.assertFalse(p.external_patch_contents_unchanged(formula, archive))

    def test_external_patch_evidence_requires_install_receipt(self):
        formula = 'class X < Formula\n  file "Patches/x/fix.diff"\nend\n'
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'x.tar.gz'
            self.write_bottle_formula(archive, 'x', formula)
            self.assertFalse(p.external_patch_contents_unchanged(formula, archive))
        self.assertTrue(p.external_patch_contents_unchanged(
            'class X < Formula\nend\n', archive))

    def adoption_fixture(self, tmp, embedded_formula=None, receipt=None):
        short = 'ripgrep'
        formula = ('class Ripgrep < Formula\n'
                   '  url "https://e.org/ripgrep-16.0.0.tar.gz"\n'
                   'end\n')
        asset = 'ripgrep-16.0.0.tahoe.bottle.tar.gz'
        tap = Path(tmp) / 'tap'
        (tap / 'Formula').mkdir(parents=True)
        rb = tap / 'Formula' / 'ripgrep.rb'
        rb.write_text(formula)
        archive = Path(tmp) / 'orig.tar.gz'
        self.write_bottle_formula(archive, short,
                                  embedded_formula or formula,
                                  receipt=receipt)
        bottle = ('  bottle do\n'
                  '    root_url "https://github.com/u/homebrew-intel/releases/download/tahoe-bottles"\n'
                  '    sha256 tahoe: "' + 'a' * 64 + '"\n'
                  '  end\n')
        promoted = formula.replace('end\n', bottle + 'end\n')
        assets = [
            {'name': asset, 'browser_download_url': 'asset-url', 'size': 1},
            {'name': 'Formula-ripgrep.rb', 'browser_download_url': 'formula-url'},
        ]
        def fake_download(url, dest):
            Path(dest).write_bytes(archive.read_bytes())
            return dest
        return {
            'formula': formula, 'asset': asset, 'tap': tap, 'rb': rb,
            'promoted': promoted, 'assets': assets,
            'download': fake_download,
        }

    def test_same_version_bottle_is_adopted_only_after_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = self.adoption_fixture(tmp)
            fragment = {}
            with patch.object(p, 'TAP_ROOT', fx['tap']), \
                 patch.object(p, 'WORK', Path(tmp) / 'work'), \
                 patch.object(p, 'release_assets', return_value=fx['assets']), \
                 patch.object(p, 'download', side_effect=fx['download']), \
                 patch.object(p, 'fetch_if_present',
                              return_value=fx['promoted'].encode()), \
                 patch.object(p, 'cache_downloaded_bottle'), \
                 patch.object(p, 'brew_install') as install, \
                 patch.object(p, 'verify_poured'), \
                 patch.object(p, 'has_test_block', return_value=False), \
                 patch.object(p, 'run'), \
                 patch.object(p, 'upload_asset') as upload:
                adopted = p.try_adopt_published_bottle(
                    'ripgrep', 0, 'u/intel', 'u/intel/ripgrep', 'ripgrep',
                    {'id': 1}, fragment, {'ripgrep': 'fp-atual'},
                    {'ripgrep': {'fp': 'fp-antigo', 'asset': fx['asset']}})
            self.assertTrue(adopted)
            self.assertEqual(fragment['ripgrep'],
                             {'fp': 'fp-atual', 'asset': fx['asset']})
            install.assert_called_once_with(
                '--force-bottle', '--include-test', '--ignore-dependencies',
                'u/intel/ripgrep')
            upload.assert_called_once()
            self.assertIn('bottle do', fx['rb'].read_text())

    def test_patched_bottle_is_adopted_when_patch_contents_are_proven(self):
        patched_formula = ('class Ripgrep < Formula\n'
                           '  url "https://e.org/ripgrep-16.0.0.tar.gz"\n'
                           '  patch do\n'
                           '    file "Patches/ripgrep/fix.diff"\n'
                           '  end\n'
                           'end\n')
        receipt = {'source': {'tap_git_head': 'b' * 40}}
        with tempfile.TemporaryDirectory() as tmp:
            fx = self.adoption_fixture(tmp, embedded_formula=patched_formula,
                                       receipt=receipt)
            fx['rb'].write_text(patched_formula)
            patch_file = fx['tap'] / 'Patches' / 'ripgrep' / 'fix.diff'
            patch_file.parent.mkdir(parents=True)
            patch_file.write_bytes(b'mesmo-patch')
            with patch.object(p, 'TAP_ROOT', fx['tap']), \
                 patch.object(p, 'WORK', Path(tmp) / 'work'), \
                 patch.object(p, 'release_assets', return_value=fx['assets']), \
                 patch.object(p, 'download', side_effect=fx['download']), \
                 patch.object(p, 'fetch_if_present',
                              return_value=fx['promoted'].encode()), \
                 patch.object(p, 'cache_downloaded_bottle'), \
                 patch.object(p, 'brew_install'), \
                 patch.object(p, 'verify_poured'), \
                 patch.object(p, 'has_test_block', return_value=False), \
                 patch.object(p, 'run'), \
                 patch.object(p.subprocess, 'check_call', return_value=None), \
                 patch.object(p, 'git_file_at_commit', return_value=b'mesmo-patch'), \
                 patch.object(p, 'upload_asset'):
                adopted = p.try_adopt_published_bottle(
                    'ripgrep', 0, 'u/intel', 'u/intel/ripgrep', 'ripgrep',
                    {'id': 1}, {}, {'ripgrep': 'fp-atual'},
                    {'ripgrep': {'fp': 'fp-antigo', 'asset': fx['asset']}})
            self.assertTrue(adopted)

    def test_same_version_bottle_is_rejected_when_embedded_source_differs(self):
        old_formula = ('class Ripgrep < Formula\n'
                       '  url "https://e.org/ripgrep-old.tar.gz"\n'
                       'end\n')
        with tempfile.TemporaryDirectory() as tmp:
            fx = self.adoption_fixture(tmp, embedded_formula=old_formula)
            with patch.object(p, 'TAP_ROOT', fx['tap']), \
                 patch.object(p, 'WORK', Path(tmp) / 'work'), \
                 patch.object(p, 'release_assets', return_value=fx['assets']), \
                 patch.object(p, 'download', side_effect=fx['download']), \
                 patch.object(p, 'brew_install') as install:
                adopted = p.try_adopt_published_bottle(
                    'ripgrep', 0, 'u/intel', 'u/intel/ripgrep', 'ripgrep',
                    {'id': 1}, {}, {'ripgrep': 'fp-atual'},
                    {'ripgrep': {'fp': 'fp-antigo', 'asset': fx['asset']}})
            self.assertFalse(adopted)
            install.assert_not_called()

    def test_failed_adoption_validation_restores_source_for_real_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = self.adoption_fixture(tmp)
            original = fx['rb'].read_text()
            with patch.object(p, 'TAP_ROOT', fx['tap']), \
                 patch.object(p, 'WORK', Path(tmp) / 'work'), \
                 patch.object(p, 'release_assets', return_value=fx['assets']), \
                 patch.object(p, 'download', side_effect=fx['download']), \
                 patch.object(p, 'fetch_if_present',
                              return_value=fx['promoted'].encode()), \
                 patch.object(p, 'cache_downloaded_bottle'), \
                 patch.object(p, 'brew_install',
                              side_effect=subprocess.CalledProcessError(1, ['brew'])), \
                 patch.object(p, 'has_test_block', return_value=False), \
                 patch.object(p.subprocess, 'run') as uninstall:
                adopted = p.try_adopt_published_bottle(
                    'ripgrep', 0, 'u/intel', 'u/intel/ripgrep', 'ripgrep',
                    {'id': 1}, {}, {'ripgrep': 'fp-atual'},
                    {'ripgrep': {'fp': 'fp-antigo', 'asset': fx['asset']}})
            self.assertFalse(adopted)
            self.assertEqual(fx['rb'].read_text(), original)
            uninstall.assert_called_once()

    def test_file_patch_without_receipt_prevents_same_version_adoption(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A fonte embutida é exatamente a atual; o que falta é a prova do
            # conteúdo do patch externo (o tarball de teste não tem receipt).
            patched = ('class Ripgrep < Formula\n'
                       '  url "https://e.org/ripgrep-16.0.0.tar.gz"\n'
                       '  patch do\n'
                       '    file "Patches/ripgrep/fix.diff"\n'
                       '  end\n'
                       'end\n')
            fx = self.adoption_fixture(tmp, embedded_formula=patched)
            fx['rb'].write_text(patched)
            with patch.object(p, 'TAP_ROOT', fx['tap']), \
                 patch.object(p, 'WORK', Path(tmp) / 'work'), \
                 patch.object(p, 'release_assets', return_value=fx['assets']), \
                 patch.object(p, 'download', side_effect=fx['download']), \
                 patch.object(p, 'brew_install') as install:
                adopted = p.try_adopt_published_bottle(
                    'ripgrep', 0, 'u/intel', 'u/intel/ripgrep', 'ripgrep',
                    {'id': 1}, {}, {'ripgrep': 'fp-atual'},
                    {'ripgrep': {'fp': 'fp-antigo', 'asset': fx['asset']}})
            self.assertFalse(adopted)
            install.assert_not_called()

    def test_delete_release_asset_treats_404_as_already_deleted(self):
        asset = {'id': 123, 'name': 'Formula-zig.rb'}
        with patch.object(p, 'api',
                          side_effect=p.ApiError(404, '/x', 'not found')) as api:
            p.delete_release_asset(asset)
        api.assert_called_once_with(
            '/repos/italoag/homebrew-intel/releases/assets/123', method='DELETE')
        with patch.object(p, 'api',
                          side_effect=p.ApiError(500, '/x', 'boom')):
            with self.assertRaises(p.ApiError):
                p.delete_release_asset(asset)

    def test_write_aux_files_uses_generated_tap_root_not_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tap = Path(tmp)
            with patch.object(p, 'TAP_ROOT', tap):
                p.write_aux_files({}, {'old-name': 'new-name'})
            self.assertEqual(json.loads((tap / 'formula_renames.json').read_text()),
                             {'old-name': 'new-name'})

    def test_exact_fp_allows_bottle_when_version_is_not_derived(self):
        # Algumas fórmulas (aom, re2, dart-sdk) não expõem versão parseável do
        # URL. O fp do plan ainda prova que o asset publicado é o conteúdo atual.
        source = 'class Aom < Formula\n  url "https://e.org/aom"\nend\n'
        entry = {'asset': 'aom-3.15.3.tahoe.bottle.tar.gz', 'fp': 'bom'}
        assets = {'aom-3.15.3.tahoe.bottle.tar.gz'}
        self.assertTrue(p.published_bottle_matches_formula(
            'aom', entry, assets, source, expected_fp='bom'))
        self.assertFalse(p.published_bottle_matches_formula(
            'aom', entry, assets, source, expected_fp='velho'))

    def test_published_bottle_survives_dependency_bump(self):
        # Mesma versão da fórmula = mesmo bottle, ainda que uma dep tenha
        # subido de patch: o publish do Homebrew também não reconstrói nesse
        # caso, e reconstruir o llvm custa 10h.
        source = ('class Jq < Formula\n'
                  '  url "https://e.org/jq-1.7.1.tar.gz"\n  revision 3\nend\n')
        self.assertTrue(p.bottle_matches_version(
            source, 'jq', 'jq-1.7.1_3.tahoe.bottle.tar.gz'))
        self.assertFalse(p.bottle_matches_version(
            source, 'jq', 'jq-1.7.1.tahoe.bottle.tar.gz'))
        self.assertFalse(p.bottle_matches_version(
            source, 'jq', 'jq-1.7.0_3.tahoe.bottle.tar.gz'))
        self.assertFalse(p.bottle_matches_version(source, 'jq', None))

    def test_wait_is_bounded_by_the_shard_deadline(self):
        # A segunda passada espera o dono publicar, mas nunca além do
        # orçamento do shard (o job morre em 6h).
        def fake_run(*args, **kwargs):
            return '' if args[1] == 'list' else 'u/intel/z3\n'
        with patch.object(p, 'run', side_effect=fake_run), \
             patch.object(p, 'brew_install'), \
             patch.object(p, 'wait_for_publish', return_value=True) as wait:
            p.install_missing_deps('u/intel/target', 'u/intel', {}, {'id': 1},
                                   {'z3'}, time.monotonic() + 600,
                                   fps={'z3': 'fp-atual'})
        self.assertGreater(wait.call_args.kwargs['timeout'], 500)
        self.assertLessEqual(wait.call_args.kwargs['timeout'], 600)
        self.assertEqual(wait.call_args.kwargs['expected_fp'], 'fp-atual')
        self.assertEqual(p.wait_left(None), 0)

    def test_ci_unbuildable_dependency_never_waits_for_ci_owner(self):
        # llvm só sai no builder dedicado; esperar na segunda passada deixaria
        # todos os shards ociosos até o fim do orçamento sem chance de o dono
        # publicar dentro da própria run do CI.
        def fake_run(*args, **kwargs):
            return '' if args[1] == 'list' else 'u/intel/llvm\n'
        with patch.object(p, 'run', side_effect=fake_run), \
             patch.object(p, 'wait_for_publish', return_value=False) as wait:
            with self.assertRaises(p.Deferred):
                p.install_missing_deps('u/intel/target', 'u/intel', {}, {'id': 1},
                                       {'llvm'}, time.monotonic() + 600)
        self.assertEqual(wait.call_args.kwargs['timeout'], 0)

    def test_node_is_dedicated_local_build_not_ci(self):
        # node já consumiu o limite inteiro de 6h do shard; deixá-lo no CI
        # duplicaria trabalho com o builder local pedido pelo usuário.
        self.assertIn('node', p.CI_UNBUILDABLE)
        self.assertIn('llvm', p.CI_UNBUILDABLE)

    def test_wait_for_publish_rejects_asset_from_previous_version(self):
        # Bump do llvm 23.1.6 -> 23.1.7: o asset velho não pode autorizar
        # adoção; foi isso que fez três shards compilarem llvm em paralelo.
        current = ('class Llvm < Formula\n'
                   '  url "https://e.org/llvm-23.1.7.tar.gz"\n'
                   '  revision 1\n'
                   'end\n')
        published_old = ('class Llvm < Formula\n'
                         '  url "https://e.org/llvm-23.1.6.tar.gz"\n'
                         '  bottle do\n'
                         '    root_url "https://github.com/u/homebrew-intel/releases/download/tahoe-bottles"\n'
                         '    sha256 tahoe: "' + 'a' * 64 + '"\n'
                         '  end\n'
                         'end\n')
        old_asset = 'llvm-23.1.6.tahoe.bottle.tar.gz'
        assets = [{'name': old_asset, 'browser_download_url': 'old'},
                  {'name': 'Formula-llvm.rb', 'browser_download_url': 'rb'}]
        with tempfile.TemporaryDirectory() as tmp:
            tap = Path(tmp)
            (tap / 'Formula').mkdir()
            (tap / 'Formula' / 'llvm.rb').write_text(current)
            with patch.object(p, 'TAP_ROOT', tap), \
                 patch.object(p, 'release_assets', return_value=assets), \
                 patch.object(p, 'combined_manifest',
                              return_value={'llvm': {'asset': old_asset,
                                                     'fp': 'fp-antigo'}}), \
                 patch.object(p, 'fetch_if_present',
                              return_value=published_old.encode()) as fetch:
                self.assertFalse(p.wait_for_publish({'id': 1}, 'llvm',
                                                    expected_fp='fp-atual'))
            fetch.assert_not_called()

    def test_wait_for_publish_uses_expected_fp_when_merging_manifests(self):
        # Fragmentos antigos de outros shards não podem sombrear a entrada boa
        # do manifesto principal; sem passar o fp ao merge, deps atuais eram
        # tratadas como "versão anterior" e o llvm ficava adiado para sempre.
        asset = 'z3-5.4.1.tahoe.bottle.tar.gz'
        assets = [{'name': asset, 'browser_download_url': 'asset'},
                  {'name': 'Formula-z3.rb', 'browser_download_url': 'rb'}]
        with tempfile.TemporaryDirectory() as tmp:
            tap = Path(tmp)
            (tap / 'Formula').mkdir()
            (tap / 'Formula' / 'z3.rb').write_text(
                'class Z3 < Formula\n  url "https://e.org/z3-5.4.1.tar.gz"\nend\n')
            with patch.object(p, 'TAP_ROOT', tap), \
                 patch.object(p, 'release_assets', return_value=assets), \
                 patch.object(p, 'combined_manifest',
                              return_value={'z3': {'asset': asset,
                                                   'fp': 'fp-atual'}}) as combined, \
                 patch.object(p, 'fetch_if_present', return_value=Z3_SOURCE.encode()):
                self.assertTrue(p.wait_for_publish({'id': 1}, 'z3',
                                                   expected_fp='fp-atual'))
            self.assertEqual(combined.call_args.kwargs['fps'],
                             {'z3': 'fp-atual'})

    def test_wait_for_publish_rejects_formula_without_bottle_block(self):
        # Um Formula-*.rb sem bloco bottle fazia o brew compilar a dependência;
        # publicação adotável precisa sempre vir com o bloco.
        source = ('class Z3 < Formula\n'
                  '  url "https://e.org/z3-5.5.0.tar.gz"\n'
                  'end\n')
        asset = 'z3-5.5.0.tahoe.bottle.tar.gz'
        assets = [{'name': asset, 'browser_download_url': 'asset'},
                  {'name': 'Formula-z3.rb', 'browser_download_url': 'rb'}]
        with tempfile.TemporaryDirectory() as tmp:
            tap = Path(tmp)
            (tap / 'Formula').mkdir()
            target = tap / 'Formula' / 'z3.rb'
            target.write_text(source)
            with patch.object(p, 'TAP_ROOT', tap), \
                 patch.object(p, 'release_assets', return_value=assets), \
                 patch.object(p, 'combined_manifest',
                              return_value={'z3': {'asset': asset,
                                                   'fp': 'fp-atual'}}), \
                 patch.object(p, 'fetch_if_present', return_value=source.encode()):
                self.assertFalse(p.wait_for_publish({'id': 1}, 'z3',
                                                    expected_fp='fp-atual'))
            self.assertEqual(target.read_text(), source)

    def test_prioritize_never_puts_a_consumer_before_its_dependency(self):
        # rust é pesado, cmake é leve e dependência dele: ordenar só por peso
        # colocaria rust antes e o cmake seria compilado como dep e de novo
        # como membro.
        graph = {'rust': ['llvm', 'cmake'], 'llvm': [], 'cmake': [], 'jq': []}
        order = p.prioritize([['jq', 'rust', 'cmake', 'llvm']], graph,
                             {'rust', 'cmake', 'llvm', 'jq'})[0]
        self.assertEqual(order[0], 'llvm')
        self.assertLess(order.index('cmake'), order.index('rust'))

    def test_adopt_skips_asset_from_previous_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            formula_dir = Path(tmp)
            target = formula_dir / 'z3.rb'
            original = ('class Z3 < Formula\n'
                        '  url "https://github.com/Z3Prover/z3/archive/refs/tags/z3-5.4.1.tar.gz"\n'
                        'end\n')
            target.write_text(original)
            release = {'id': 1}
            old_asset = 'z3-5.4.0.tahoe.bottle.tar.gz'
            assets = [{'name': 'Formula-z3.rb', 'browser_download_url': 'u'},
                      {'name': old_asset, 'browser_download_url': 'old'}]
            with patch.object(p, 'run', return_value='u/intel/z3\n'), \
                 patch.object(p, 'release_assets', return_value=assets), \
                 patch.object(p, 'combined_manifest',
                              return_value={'z3': {'asset': old_asset}}), \
                 patch.object(p, 'fetch_if_present', return_value=Z3_SOURCE.encode()):
                p.adopt_bottles(release, 'u/intel/target', formula_dir)
            # O bottle publicado é do z3 5.4.0 e a fórmula já está em 5.4.1.
            self.assertEqual(target.read_text(), original)

    def test_adopt_keeps_formula_whose_bottle_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            formula_dir = Path(tmp)
            (formula_dir / 'z3.rb').write_text(
                'class Z3 < Formula\n'
                '  url "https://github.com/Z3Prover/z3/archive/refs/tags/z3-5.4.1.tar.gz"\n'
                'end\n')
            release = {'id': 1}
            assets = [{'name': 'Formula-z3.rb', 'browser_download_url': 'u'},
                      {'name': 'z3-5.4.1.tahoe.bottle.tar.gz',
                       'browser_download_url': 'b'}]
            with patch.object(p, 'run', return_value='u/intel/z3\n'), \
                 patch.object(p, 'release_assets', return_value=assets), \
                 patch.object(p, 'combined_manifest',
                              return_value={'z3': {'asset': 'z3-5.4.1.tahoe.bottle.tar.gz',
                                                   'fp': 'fp-atual'}}) as combined, \
                 patch.object(p, 'fetch_if_present', return_value=Z3_SOURCE.encode()):
                p.adopt_bottles(release, 'u/intel/target', formula_dir,
                                {'z3': 'fp-atual'})
            combined.assert_called_once_with(release, assets,
                                             fps={'z3': 'fp-atual'})
            self.assertIn('bottle do', (formula_dir / 'z3.rb').read_text())

class CombinedManifestTests(unittest.TestCase):
    def setUp(self):
        p._manifest_cache.clear()

    def assets(self, *names):
        return [{'name': n, 'browser_download_url': 'url/' + n} for n in names]

    def test_merge_prefers_fp_matching_entry_over_stale(self):
        # certifi migrando de shard deixa fps velhos em fragmentos de outros
        # shards: o correto não pode ser sombreado pelo "último ganha".
        frags = {
            'manifest-0.json': json.dumps({'certifi': {'fp': 'velho'}}),
            'manifest-4.json': json.dumps({'certifi': {'fp': 'velho2'}}),
            'manifest-1.json': json.dumps({'certifi': {'fp': 'bom'}}),
        }
        with patch.object(p, 'load_manifest', return_value={}),              patch.object(p, 'fetch_if_present',
                          side_effect=lambda url: frags[url[4:]].encode()):
            got = p.combined_manifest({'id': 1}, self.assets(
                'manifest-0.json', 'manifest-1.json', 'manifest-4.json'),
                fps={'certifi': 'bom'})
        self.assertEqual(got['certifi']['fp'], 'bom')

    def test_merge_without_fps_keeps_last_write_wins(self):
        frags = {
            'manifest-0.json': json.dumps({'certifi': {'fp': 'a'}}),
            'manifest-1.json': json.dumps({'certifi': {'fp': 'b'}}),
        }
        with patch.object(p, 'load_manifest', return_value={}),              patch.object(p, 'fetch_if_present',
                          side_effect=lambda url: frags[url[4:]].encode()):
            got = p.combined_manifest({'id': 1}, self.assets(
                'manifest-0.json', 'manifest-1.json'))
        self.assertEqual(got['certifi']['fp'], 'b')

    def test_merge_fp_matching_entry_is_updated_by_newer_match(self):
        # Duas entradas com o fp do plan: a segunda ganha normalmente.
        frags = {
            'manifest-0.json': json.dumps(
                {'certifi': {'fp': 'bom', 'asset': 'a'}}),
            'manifest-1.json': json.dumps(
                {'certifi': {'fp': 'bom', 'asset': 'b'}}),
        }
        with patch.object(p, 'load_manifest', return_value={}),              patch.object(p, 'fetch_if_present',
                          side_effect=lambda url: frags[url[4:]].encode()):
            got = p.combined_manifest({'id': 1}, self.assets(
                'manifest-0.json', 'manifest-1.json'), fps={'certifi': 'bom'})
        self.assertEqual(got['certifi']['asset'], 'b')

    def test_merge_tap_qualified_fp_keys_use_short_name(self):
        frags = {
            'manifest-2.json': json.dumps({'opencode': {'fp': 'velho'}}),
            'manifest-3.json': json.dumps({'opencode': {'fp': 'bom'}}),
        }
        with patch.object(p, 'load_manifest', return_value={}),              patch.object(p, 'fetch_if_present',
                          side_effect=lambda url: frags[url[4:]].encode()):
            got = p.combined_manifest({'id': 1}, self.assets(
                'manifest-3.json', 'manifest-2.json'),
                fps={'anomalyco/tap/opencode': 'bom'})
        self.assertEqual(got['opencode']['fp'], 'bom')


class LocalModeTests(unittest.TestCase):
    def test_local_rebuild_targets_parses_env(self):
        with patch.dict(os.environ, {'PIPELINE_LOCAL_REBUILD': ' llvm , rust ,,'}):
            self.assertEqual(p.local_rebuild_targets(), {'llvm', 'rust'})
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(p.local_rebuild_targets(), set())


    def test_local_formula_override_rewrites_only_named_formula(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / '.work'
            tap = root / 'tap'
            (work / 'formula-overrides').mkdir(parents=True)
            (tap / 'Formula').mkdir(parents=True)
            (work / 'formula-overrides' / 'rust.rb').write_text('class Rust < Formula\nend\n')
            (tap / 'Formula' / 'rust.rb').write_text('atual')
            (tap / 'Formula' / 'node.rb').write_text('intacto')
            with patch.object(p, 'WORK', work), patch.object(p, 'TAP_ROOT', tap):
                p.apply_local_formula_overrides()
            self.assertEqual((tap / 'Formula' / 'rust.rb').read_text(),
                             'class Rust < Formula\nend\n')
            self.assertEqual((tap / 'Formula' / 'node.rb').read_text(), 'intacto')

    def test_forced_file_members_reads_rebuild_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'rebuild.txt').write_text(
                '# comentario\nmerve\nedencommon # inline\n\n')
            with patch.object(p, 'ROOT', root):
                self.assertEqual(p.forced_file_members(),
                                 {'merve', 'edencommon'})
            (root / 'rebuild.txt').unlink()
            with patch.object(p, 'ROOT', root):
                self.assertEqual(p.forced_file_members(), set())

    def test_local_rebuild_target_enters_build_set_even_when_plan_published(self):
        # O comentário da feature promete rebuild local sobre plan.json antigo;
        # sem entrar em build_set, PIPELINE_LOCAL_ONLY filtrava o membro fora.
        # O teste da montagem da fila inteira é indireto: aqui cobrimos a
        # união de alvos que alimenta build_set no modo local.
        with patch.dict(os.environ, {'PIPELINE_LOCAL_REBUILD': 'node'}, clear=True), \
             patch.object(p, 'forced_file_members', return_value={'merve'}):
            forced = p.local_forced_shorts()
        self.assertEqual(forced, {'merve', 'node'})

    def test_installed_member_is_uninstalled_only_when_requested(self):
        args = ('rust', 0, 'u/intel', 'u/intel/rust', 'rust', set(), {}, {},
                {}, {}, 'url', {})
        installed = {'installed': [{'version': '1.0'}]}
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(p, 'formula_info', return_value=installed), \
             patch.object(p, 'run') as run:
            with self.assertRaisesRegex(p.Skipped, 'PIPELINE_LOCAL_REBUILD'):
                p.process_member(*args, local=True)
            run.assert_not_called()

    def test_requested_member_removes_keg_before_building(self):
        args = ('rust', 0, 'u/intel', 'u/intel/rust', 'rust', set(), {}, {},
                {}, {}, 'url', {})
        installed = {'installed': [{'version': '1.0'}]}
        with patch.dict(os.environ, {'PIPELINE_LOCAL_REBUILD': 'rust'}), \
             patch.object(p, 'formula_info', return_value=installed), \
             patch.object(p, 'run') as run, \
             patch.object(p.subprocess, 'run', side_effect=RuntimeError('probe')):
            with self.assertRaisesRegex(RuntimeError, 'probe'):
                p.process_member(*args, local=True)
            self.assertEqual(run.call_args.args, ('brew', 'uninstall', '--force',
                                                  '--ignore-dependencies',
                                                  'rust'))

    def test_local_run_restores_the_users_tap_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            brew = Path(tmp) / 'brew'
            tap = brew / 'Library/Taps/u/homebrew-intel'
            tap.mkdir(parents=True)
            (tap / 'marker').write_text('clone do usuário')
            root = Path(tmp) / 'checkout'
            root.mkdir()
            with patch.object(p, 'TAP_ROOT', root), \
                 patch.object(p, 'run', return_value=str(brew) + '\n'), \
                 patch.object(p, '_tap_backup', None):
                p.link_own_tap('u', 'homebrew-intel', 'u/intel')
                # O build escreve no checkout; o clone do usuário fica guardado
                # com ponto inicial para o brew não listá-lo como tap.
                self.assertTrue(tap.is_symlink())
                self.assertEqual(tap.resolve(), root.resolve())
                p.restore_tap()
                self.assertFalse(tap.is_symlink())
                self.assertEqual((tap / 'marker').read_text(), 'clone do usuário')
                self.assertFalse(tap.with_name('.homebrew-intel.orig').exists())

    def test_interrupted_run_gets_the_clone_back_before_building(self):
        for name in ('.homebrew-intel.orig', 'homebrew-intel.orig'):
            with tempfile.TemporaryDirectory() as tmp:
                brew = Path(tmp) / 'brew'
                parent = brew / 'Library/Taps/u'
                parent.mkdir(parents=True)
                (parent / name).mkdir()
                (parent / name / 'marker').write_text('clone')
                (parent / 'homebrew-intel').symlink_to(Path(tmp) / 'apagado',
                                                       target_is_directory=True)
                with patch.object(p, 'run', return_value=str(brew) + '\n'), \
                     patch.object(p, '_tap_backup', None):
                    p.recover_tap('u', 'homebrew-intel')
                    tap = parent / 'homebrew-intel'
                    self.assertFalse(tap.is_symlink())
                    self.assertEqual((tap / 'marker').read_text(), 'clone')

    def test_release_assets_uses_short_cache_and_upload_invalidates_it(self):
        # Cada listagem custa ~10 páginas no release atual; repetir isso por
        # membro/shard foi o que esgotou o rate limit da instalação.
        p._release_assets_cache.clear()
        def fake_api(path, data=None, binary=False, method=None):
            if '&page=' in path:
                page = int(path.split('&page=', 1)[1])
                return [{'name': 'a'}] if page == 1 else []
            return {'name': 'uploaded'}
        with tempfile.TemporaryDirectory() as tmp,              patch.object(p, 'repo', return_value='u/homebrew-intel'),              patch.object(p.time, 'monotonic', return_value=100.0),              patch.object(p, 'api', side_effect=fake_api) as api:
            self.assertEqual(p.release_assets(1), [{'name': 'a'}])
            self.assertEqual(p.release_assets(1), [{'name': 'a'}])
            # Duas chamadas de listagem (page=1/page=2), não quatro.
            self.assertEqual(api.call_count, 2)
            path = Path(tmp) / 'x'
            path.write_text('x')
            p.upload_asset(1, path)
            self.assertNotIn(1, p._release_assets_cache)
        p._release_assets_cache.clear()



if __name__ == '__main__':
    unittest.main()
