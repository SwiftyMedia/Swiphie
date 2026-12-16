from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from swiphie.config import Config
from swiphie.deriver import CandidatePair
from swiphie.discovery import candidate_for_hash
from swiphie.parser import PlayerConfigEntry, merge_player_config_entry
from swiphie.probe import (
    _dedupe_pairs,
    _merge_aliases,
    _registry_needs_update,
    run_player_probe,
)
from swiphie.registry import (
    empty_registry,
    update_registry_entry,
    write_registry_atomic,
)

SHA = "b" * 64
URL = "https://www.youtube.com/s/player/16ee6936/player_ias.vflset/en_GB/base.js"


class ProbeHelperTests(unittest.TestCase):
    def test_registry_needs_update(self) -> None:
        registry = empty_registry()
        self.assertTrue(
            _registry_needs_update(
                registry,
                None,
                player_hash="16ee6936",
                player_url=URL,
                sha256=SHA,
                config_path="registry/player_configs.json",
                update_current=True,
                config_changed=False,
            )
        )

        update_registry_entry(
            registry,
            "16ee6936",
            URL,
            SHA,
            "registry/player_configs.json",
            now="2026-11-26T00:00:00Z",
        )
        existing = registry.players[0]
        self.assertFalse(
            _registry_needs_update(
                registry,
                existing,
                player_hash="16ee6936",
                player_url=URL,
                sha256=SHA,
                config_path="registry/player_configs.json",
                update_current=True,
                config_changed=False,
            )
        )
        self.assertTrue(
            _registry_needs_update(
                registry,
                existing,
                player_hash="16ee6936",
                player_url=URL,
                sha256=SHA,
                config_path="registry/player_configs.json",
                update_current=True,
                config_changed=True,
            )
        )

    def test_merge_aliases_excludes_primary(self) -> None:
        self.assertEqual(
            _merge_aliases(("aaaaaaa1",), "bbbbbbb2", "ccccccc3", "bbbbbbb2"),
            ("aaaaaaa1", "ccccccc3"),
        )

    def test_dedupe_pairs(self) -> None:
        pairs = [
            CandidatePair("A(1,2,INPUT)", "Ax"),
            CandidatePair("A(1,2,INPUT)", "Ax"),
            CandidatePair("B(1,2,INPUT)", "Bx"),
        ]
        self.assertEqual(
            _dedupe_pairs(pairs),
            [
                CandidatePair("A(1,2,INPUT)", "Ax"),
                CandidatePair("B(1,2,INPUT)", "Bx"),
            ],
        )


class HourlyProbeTests(unittest.TestCase):
    """Two known players, with ``current`` on the second"""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.config = Config(
            player_registry_path=root / "player_registry.json",
            player_configs_path=root / "player_configs.json",
            releases_dir=root / "releases",
            client_version="1.20260213.01.00",
        )
        registry = empty_registry()
        for player_hash in ("aaaaaaa1", "bbbbbbb2"):
            merge_player_config_entry(
                self.config.player_configs_path,
                player_hash,
                PlayerConfigEntry(
                    sig="A(1,2,INPUT)", n_class="Ax", sts=20800, aliases=()
                ),
            )
            update_registry_entry(
                registry,
                player_hash,
                candidate_for_hash(player_hash, "test").player_url,
                SHA,
                str(self.config.player_configs_path),
                now="2026-12-16T00:00:00Z",
            )
        write_registry_atomic(self.config.player_registry_path, registry)
        self.before = self._files()

    def _files(self) -> tuple[str, str]:
        return (
            self.config.player_registry_path.read_text(encoding="utf-8"),
            self.config.player_configs_path.read_text(encoding="utf-8"),
        )

    def _probe(self, *served: str, **options: object):
        candidates = [candidate_for_hash(item, "iframe-api") for item in served]
        with (
            patch(
                "swiphie.probe.discover_player_candidates", return_value=candidates
            ),
            patch(
                "swiphie.probe.load_player_source", side_effect=RuntimeError("fetched")
            ) as fetch,
        ):
            return run_player_probe(self.config, **options), fetch

    def test_known_players_change_nothing(self) -> None:
        for served in (("aaaaaaa1", "bbbbbbb2"), ("bbbbbbb2", "aaaaaaa1")):
            result, fetch = self._probe(*served)
            self.assertTrue(result.ok)
            self.assertEqual(result.success.action, "unchanged")
            fetch.assert_not_called()
            self.assertEqual(self._files(), self.before)

    def test_new_player_gets_the_full_test(self) -> None:
        result, fetch = self._probe("aaaaaaa1", "ccccccc3")
        fetch.assert_called_once()
        self.assertFalse(result.ok)
        self.assertEqual(result.failure.player_hash, "ccccccc3")
        self.assertEqual(self._files(), self.before)

    def test_requested_player_becomes_current(self) -> None:
        result, fetch = self._probe(player_hash="aaaaaaa1")
        self.assertEqual(result.success.action, "current-updated")
        fetch.assert_not_called()
        self.assertNotEqual(self._files(), self.before)


if __name__ == "__main__":
    unittest.main()
