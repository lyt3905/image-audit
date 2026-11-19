"""Verify the published command-line entry points."""
import subprocess, sys, unittest
from pathlib import Path

class CliDeliveryScopeTests(unittest.TestCase):
    def test_help_exposes_setup_workflow_and_desktop_commands(self):
        p=subprocess.run([sys.executable,'-m','mye_c_automation','--help'],capture_output=True,text=True)
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn('configure',p.stdout);self.assertIn('workflow',p.stdout)
        self.assertIn('ui',p.stdout)
        p=subprocess.run([sys.executable,'-m','mye_c_automation','ui','--help'],capture_output=True,text=True)
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn('--config-dir',p.stdout)

    def test_legacy_desktop_data_stays_out_of_active_package(self):
        import mye_c_automation
        root=Path(mye_c_automation.__file__).parent
        self.assertFalse((root/'desktop_data.py').exists())
