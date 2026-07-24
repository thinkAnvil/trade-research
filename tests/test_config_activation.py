from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trade_research.runtime.config_activation import (
    MAX_RUNTIME_CONFIG_BYTES,
    RuntimeConfigActivationError,
    capture_regular_config,
    install_captured_config,
    staged_at_active_location,
)


class RuntimeConfigActivationFileTest(unittest.TestCase):

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.active = self.root / "active.yaml"
        self.candidate = self.root / "candidate.yaml"
        self.active.write_bytes(b"schemaVersion: 1\nactiveStrategy: old\n")
        self.candidate.write_bytes(b"schemaVersion: 1\nactiveStrategy: new\n")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_exact_candidate_bytes_are_installed_and_durable_hash_is_returned(self):
        active = capture_regular_config(self.active)
        candidate = capture_regular_config(self.candidate)

        digest = install_captured_config(
            self.active,
            candidate,
            expected_active_sha256=active.sha256,
        )

        self.assertEqual(self.active.read_bytes(), candidate.payload)
        self.assertEqual(digest, "sha256:" + candidate.sha256)
        self.assertEqual(
            digest,
            "sha256:" + hashlib.sha256(self.active.read_bytes()).hexdigest(),
        )

    def test_active_change_after_capture_blocks_without_overwriting_it(self):
        active = capture_regular_config(self.active)
        candidate = capture_regular_config(self.candidate)
        changed = b"schemaVersion: 1\nactiveStrategy: operator-change\n"
        self.active.write_bytes(changed)

        with self.assertRaises(RuntimeConfigActivationError):
            install_captured_config(
                self.active,
                candidate,
                expected_active_sha256=active.sha256,
            )

        self.assertEqual(self.active.read_bytes(), changed)

    def test_staged_validation_uses_captured_bytes_beside_active_and_cleans_up(self):
        candidate = capture_regular_config(self.candidate)

        with staged_at_active_location(
            candidate,
            active_path=self.active,
        ) as staged:
            self.assertEqual(staged.parent, self.active.parent)
            self.assertEqual(staged.read_bytes(), candidate.payload)
            staged_path = staged

        self.assertFalse(staged_path.exists())

    def test_symlink_hardlink_empty_and_oversize_are_rejected(self):
        symlink = self.root / "candidate-link.yaml"
        symlink.symlink_to(self.candidate)
        hardlink = self.root / "candidate-hardlink.yaml"
        os.link(self.candidate, hardlink)
        empty = self.root / "empty.yaml"
        empty.write_bytes(b"")
        oversize = self.root / "oversize.yaml"
        with oversize.open("wb") as stream:
            stream.truncate(MAX_RUNTIME_CONFIG_BYTES + 1)

        for path in (symlink, self.candidate, hardlink, empty, oversize):
            with self.subTest(path=path), self.assertRaises(
                RuntimeConfigActivationError
            ):
                capture_regular_config(path)

    def test_parent_directory_symlink_is_rejected(self):
        real_parent = self.root / "real"
        real_parent.mkdir()
        target = real_parent / "runtime.yaml"
        target.write_text("schemaVersion: 1\n", encoding="utf-8")
        linked_parent = self.root / "linked"
        linked_parent.symlink_to(real_parent, target_is_directory=True)

        with self.assertRaises(RuntimeConfigActivationError):
            capture_regular_config(linked_parent / "runtime.yaml")

    def test_directory_fsync_failure_is_reported_and_caller_must_not_run(self):
        active = capture_regular_config(self.active)
        candidate = capture_regular_config(self.candidate)

        with patch(
            "trade_research.runtime.config_activation._fsync_directory",
            side_effect=OSError("durability unavailable"),
        ), self.assertRaises(RuntimeConfigActivationError):
            install_captured_config(
                self.active,
                candidate,
                expected_active_sha256=active.sha256,
            )


if __name__ == "__main__":
    unittest.main()
