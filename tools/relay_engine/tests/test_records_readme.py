"""Pin the census-safe Authority recovery notices in the Engine README."""
from pathlib import Path
import unittest


_FORMS = (
    b"Never put a store file or a project's approval folder back by hand, whether the engine is running or stopped; to go back to an earlier copy, stop the engine and restore through the restore steps, which report what the restore removed.",
    b"If an older copy of the store file is put back by hand in place of the one the engine uses, while the engine is running or after it stopped suddenly (a crash, a power loss or a forced quit), and the approval folder had not yet caught up with a go-ahead issued just before, that go-ahead can be lost, and the go-ahead it replaced is back in force; the 'undone' notice names the lost go-ahead; no view lists a seat's live go-aheads yet.",
    b'If the approval folder breaks at the same moment a failed change is being undone, and then an older store file is put back by hand in place of the one the engine uses, while the engine is running or after it stopped, and the folder is repaired with its old entries before the engine starts again, the change the operator was told failed may be completed at that start, with a notice saying so.',
)


class RecordsReadmeTests(unittest.TestCase):
    def test_readme_carries_o3_to_o5(self):
        lines = (Path(__file__).resolve().parents[1] / 'README.md').read_bytes().splitlines()
        for ordinal, form in enumerate(_FORMS, start=3):
            self.assertIn(form, lines, f'Engine README changed or omitted O{ordinal}')
