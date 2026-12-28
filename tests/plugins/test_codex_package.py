"""The marketplace must install a complete, relocatable Codex plugin bundle."""
from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]


class CodexPluginPackageTests(unittest.TestCase):
    def test_marketplace_resolves_complete_relocatable_bundle(self):
        marketplace = json.loads((ROOT / '.agents/plugins/marketplace.json').read_text())
        self.assertEqual(marketplace['name'], 'quirq-ai')
        entries = [p for p in marketplace['plugins'] if p['name'] == 'quirq']
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry['policy'], {
            'installation': 'AVAILABLE', 'authentication': 'ON_INSTALL',
        })
        self.assertEqual(entry['source']['source'], 'local')
        source = (ROOT / entry['source']['path']).resolve()
        self.assertTrue(source.is_relative_to(ROOT))
        with tempfile.TemporaryDirectory() as tmp:
            cached = (Path(tmp) / 'cache/quirq').resolve()
            shutil.copytree(source, cached)
            manifest = json.loads((cached / '.codex-plugin/plugin.json').read_text())
            self.assertEqual(manifest['name'], entry['name'])
            self.assertEqual(manifest['interface']['displayName'], 'XO Space')
            self.assertRegex(manifest['version'], r'^\d+\.\d+\.\d+(?:\+[a-zA-Z0-9.-]+)?$')
            paths = [manifest['skills']]
            interface = manifest['interface']
            paths += [interface[k] for k in ('composerIcon', 'logo', 'logoDark')]
            paths += interface.get('screenshots', [])
            for value in paths:
                resolved = (cached / value).resolve()
                self.assertTrue(resolved.is_relative_to(cached))
                self.assertTrue(resolved.exists(), value)
            skills = {p.parent.name for p in (cached / manifest['skills']).glob('*/SKILL.md')}
            self.assertEqual(skills, {'quirq', 'quirq-install', 'quirq-start', 'quirq-status', 'quirq-onboarding'})
            onboarding = manifest['extensions']['com.openai']['onboardingSkill']
            self.assertTrue((cached / onboarding).resolve().is_relative_to(cached))
            self.assertTrue((cached / onboarding).is_file())
            for name in skills:
                skill = cached / manifest['skills'] / name / 'SKILL.md'
                self.assertIn(f'name: {name}\n', skill.read_text())
            for script in ('space.sh', 'discover.sh'):
                self.assertTrue((cached / 'scripts' / script).is_file())
            # Merely installing the package must not start a server in its cache.
            self.assertFalse((cached / 'hooks').exists())
            self.assertTrue((cached / '.mcp.json').is_file())
            self.assertEqual(manifest['mcpServers'], './.mcp.json')
            self.assertTrue((cached / 'mcp/server.py').is_file())
            self.assertTrue((cached / 'ui/dashboard.html').is_file())
            self.assertFalse((cached / 'server.py').exists())

    def test_upload_archive_is_relocatable_and_excludes_state(self):
        root = ROOT / "plugins/codex"
        spec = importlib.util.spec_from_file_location('quirq_space_packager', root / 'scripts/package_plugin.py')
        packager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(packager)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'plugin.zip'
            packager.package(archive)
            with ZipFile(archive) as zipped:
                self.assertIsNone(zipped.testzip())
                names = zipped.namelist()
                self.assertEqual(zipped.read('plugin.json'), zipped.read('.codex-plugin/plugin.json'))
                for name in ('.mcp.json', 'mcp/server.py', 'ui/dashboard.html', 'skills/quirq-onboarding/SKILL.md'):
                    self.assertIn(name, names)
                self.assertNotIn('.agents/plugins/marketplace.json', names)
                self.assertFalse(any(n.startswith('plugins/') for n in names))
                self.assertFalse(any('.xo/' in n or '__pycache__' in n or n.endswith(('AGENTS.md', '.pyc', '.env')) for n in names))
                # Tests live in the repo's tests/, never in what users install.
                self.assertFalse(any(n.startswith('tests/') for n in names))
            packager.package(archive, marketplace=True)
            with ZipFile(archive) as zipped:
                marketplace = json.loads(zipped.read('.agents/plugins/marketplace.json'))
                source = marketplace['plugins'][0]['source']['path'][2:]
                self.assertIn(source + '/.codex-plugin/plugin.json', zipped.namelist())

    def test_claude_marketplace_still_resolves_its_original_bundle(self):
        marketplace = json.loads((ROOT / '.claude-plugin/marketplace.json').read_text())
        entry = next(p for p in marketplace['plugins'] if p['name'] == 'quirq')
        self.assertEqual(entry['source'], './plugins/claude_code')
        self.assertTrue((ROOT / entry['source'] / '.claude-plugin/plugin.json').is_file())

    def test_discovery_is_shared_without_drift(self):
        self.assertEqual((ROOT / "plugins/claude_code/scripts/discover.sh").read_bytes(),
                         (ROOT / "plugins/codex/scripts/discover.sh").read_bytes())


if __name__ == '__main__':
    unittest.main()
