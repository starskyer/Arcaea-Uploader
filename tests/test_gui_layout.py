"""Run visible layout checks in a child so a geometry loop cannot hang the suite."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


class GuiLayoutTests(unittest.TestCase):
    def test_high_dpi_layout_settles_before_a_modal_and_after_resizing(self):
        probe = textwrap.dedent("""\
            import faulthandler
            from pathlib import Path
            from tempfile import TemporaryDirectory
            import tkinter as tk
            from arcaea_uploader.gui import UploaderApp
            from arcaea_uploader.settings import default_settings, save_settings

            faulthandler.dump_traceback_later(10, exit=True)
            try:
                root = tk.Tk()
            except tk.TclError as exc:
                print('SKIP: ' + str(exc))
                raise SystemExit(0)
            root.tk.call('tk', 'scaling', 2.0)
            with TemporaryDirectory() as directory:
                config = Path(directory) / 'config.json'
                save_settings(config, default_settings())
                app = UploaderApp(root, config)
                root.update()
                for width in (1379, 1380, 1171, 1379):
                    root.geometry(f'{width}x1320')
                    # Native Windows dialogs service pending layout work before
                    # becoming visible. This drain used to loop indefinitely.
                    root.update_idletasks()
                    cards = [button.master.master for button in app.stage_buttons]
                    before = [(card.winfo_width(), card.winfo_height()) for card in cards]
                    for _ in range(3):
                        root.update_idletasks()
                    assert before == [(card.winfo_width(), card.winfo_height()) for card in cards]
                    for button in app.stage_buttons:
                        assert button.winfo_ismapped(), (width, str(button))
                        assert button.winfo_height() >= button.winfo_reqheight(), (
                            width, str(button), button.winfo_height(), button.winfo_reqheight(), before)
                app.close()
            faulthandler.cancel_dump_traceback_later()
            print('Layout settled')
            """)
        repository = Path(__file__).resolve().parents[1]
        try:
            result = subprocess.run([sys.executable, "-c", probe], cwd=repository,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"}, capture_output=True,
                text=True, encoding="utf-8", timeout=15)
        except subprocess.TimeoutExpired as exc:
            self.fail(f"High-DPI layout did not settle: {exc.stderr}")
        if result.stdout.startswith("SKIP:"):
            self.skipTest(result.stdout.strip())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Layout settled", result.stdout)


if __name__ == "__main__":
    unittest.main()
