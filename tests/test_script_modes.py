"""Every scripts/*.sh is documented as a command to run directly, so it must be executable."""

import glob
import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestShellScriptsAreExecutable(unittest.TestCase):
    def test_every_script_can_be_run_as_the_docs_show(self):
        scripts = sorted(glob.glob(os.path.join(REPO, "scripts", "*.sh")))
        self.assertTrue(scripts, "no scripts found; the glob is wrong")
        for path in scripts:
            with self.subTest(script=os.path.basename(path)):
                self.assertTrue(os.access(path, os.X_OK), "not executable: git update-index --chmod=+x")


if __name__ == "__main__":
    unittest.main()
