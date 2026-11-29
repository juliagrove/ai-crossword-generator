import copy
import json
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from crossword.services.crossword_service import CrosswordService


class CrosswordRepairTests(SimpleTestCase):
    def setUp(self):
        self.service = CrosswordService(None)

    def repair_fixture(self):
        return self.layout_from_entries(
            (("CHICKEN", 4, 1, "h"), ("NINJA", 4, 7, "v"), ("CAR", 8, 6, "h")),
            size=12,
        )

    def layout_from_entries(self, entries, size=28):
        grid = [
            [
                {"letter": "-", "across_number": None, "down_number": None}
                for _ in range(size)
            ]
            for _ in range(size)
        ]
        placed = {}
        for number, (word, row, col, direction) in enumerate(
            entries, start=1
        ):
            self.service._place_letters(grid, word, row, col, direction, 0, number)
            placed[word] = {
                "number": number,
                "direction": direction,
                "first_letter": (row, col),
            }
        return grid, placed

    def assert_connected_cells(self, grid):
        occupied = {
            (r, c)
            for r, row in enumerate(grid)
            for c, cell in enumerate(row)
            if cell["letter"] != "-"
        }
        if not occupied:
            return
        pending = [next(iter(occupied))]
        visited = set()
        while pending:
            row, col = pending.pop()
            if (row, col) in visited:
                continue
            visited.add((row, col))
            pending.extend(
                neighbor
                for neighbor in (
                    (row - 1, col), (row + 1, col),
                    (row, col - 1), (row, col + 1),
                )
                if neighbor in occupied and neighbor not in visited
            )
        self.assertEqual(visited, occupied)

    def assert_valid_layout(self, grid, placed):
        numbers = [info["number"] for info in placed.values()]
        self.assertEqual(len(numbers), len(set(numbers)))
        expected = {}
        expected_runs = set()
        for word, info in placed.items():
            row, col = info["first_letter"]
            direction = info["direction"]
            expected_runs.add((row, col, direction, word))
            dr, dc = (0, 1) if direction == "h" else (1, 0)
            key = "across_number" if direction == "h" else "down_number"
            for offset, letter in enumerate(word):
                r, c = row + dr * offset, col + dc * offset
                self.assertTrue(0 <= r < len(grid) and 0 <= c < len(grid[r]))
                cell = expected.setdefault(
                    (r, c),
                    {"letter": letter, "across_number": None, "down_number": None},
                )
                self.assertEqual(cell["letter"], letter)
                self.assertIsNone(cell[key])
                cell[key] = info["number"]
        for r, row in enumerate(grid):
            for c, cell in enumerate(row):
                wanted = expected.get(
                    (r, c),
                    {"letter": "-", "across_number": None, "down_number": None},
                )
                for key, value in wanted.items():
                    self.assertEqual(cell[key], value, (r, c, key))

        # Check maximal runs as well as metadata: touching words must not create
        # an extra, unclued across/down answer.
        actual_runs = set()
        for direction, dr, dc in (("h", 0, 1), ("v", 1, 0)):
            for r, row in enumerate(grid):
                for c, cell in enumerate(row):
                    if cell["letter"] == "-":
                        continue
                    pr, pc = r - dr, c - dc
                    if pr >= 0 and pc >= 0 and grid[pr][pc]["letter"] != "-":
                        continue
                    letters = []
                    nr, nc = r, c
                    while (
                        nr < len(grid)
                        and nc < len(row)
                        and grid[nr][nc]["letter"] != "-"
                    ):
                        letters.append(grid[nr][nc]["letter"])
                        nr += dr
                        nc += dc
                    if len(letters) > 1:
                        actual_runs.add((r, c, direction, "".join(letters)))
        self.assertEqual(actual_runs, expected_runs)
        self.assert_connected_cells(grid)

    def test_repair_moves_a_word_to_increase_density_without_dropping_words(self):
        grid, placed = self.repair_fixture()
        self.assert_valid_layout(grid, placed)
        original_score = self.service._layout_score(grid, placed)
        repaired_grid, repaired_words = self.service._repair_layout(grid, placed)
        self.assertEqual(set(repaired_words), set(placed))
        self.assertGreater(
            self.service._layout_score(repaired_grid, repaired_words)[1],
            original_score[1],
        )
        self.assertTrue(
            any(
                repaired_words[word]["first_letter"] != info["first_letter"]
                or repaired_words[word]["direction"] != info["direction"]
                for word, info in placed.items()
            )
        )
        self.assert_valid_layout(repaired_grid, repaired_words)

    def test_repair_leaves_original_grid_and_metadata_untouched(self):
        grid, placed = self.repair_fixture()
        snapshot = copy.deepcopy((grid, placed))
        repaired_grid, repaired_words = self.service._repair_layout(grid, placed)
        self.assertEqual((grid, placed), snapshot)
        self.assertIsNot(repaired_grid, grid)
        self.assertIsNot(repaired_words, placed)
        repaired_grid[0][0]["letter"] = "X"
        next(iter(repaired_words.values()))["first_letter"] = (0, 0)
        self.assertEqual((grid, placed), snapshot)

    def test_removal_preserves_shared_letters_and_original_survivor_numbers(self):
        grid, placed = self.repair_fixture()
        snapshot = copy.deepcopy((grid, placed))
        remaining_grid, remaining = self.service._without_words(grid, placed, {"CAR"})
        self.assertEqual(set(remaining), {"CHICKEN", "NINJA"})
        self.assertEqual(remaining["CHICKEN"]["number"], 1)
        self.assertEqual(remaining["NINJA"]["number"], 2)
        self.assertEqual(
            remaining_grid[8][7],
            {"letter": "A", "across_number": None, "down_number": 2},
        )
        self.assertEqual(remaining_grid[8][6]["letter"], "-")
        self.assert_valid_layout(remaining_grid, remaining)
        remaining_grid[0][0]["letter"] = "X"
        remaining["CHICKEN"]["first_letter"] = (0, 0)
        self.assertEqual((grid, placed), snapshot)

    def test_removing_two_crossing_words_clears_their_shared_letter(self):
        grid, placed = self.repair_fixture()
        remaining_grid, remaining = self.service._without_words(
            grid, placed, {"NINJA", "CAR"}
        )
        self.assertEqual(remaining_grid[8][7]["letter"], "-")
        self.assertEqual(
            remaining_grid[4][7],
            {"letter": "N", "across_number": 1, "down_number": None},
        )
        self.assert_valid_layout(remaining_grid, remaining)

    def test_zero_budget_returns_original_layout_without_search(self):
        grid, placed = self.repair_fixture()
        snapshot = copy.deepcopy((grid, placed))
        with patch.object(self.service, "_REPAIR_NODE_LIMIT", 0):
            with patch.object(self.service, "_ranked_placements") as rank:
                result = self.service._repair_layout(grid, placed)
        rank.assert_not_called()
        self.assertEqual(result, snapshot)
        self.assertEqual((grid, placed), snapshot)

    def test_exhausted_budget_rolls_back_a_partially_restored_pair(self):
        grid, placed = self.repair_fixture()
        snapshot = copy.deepcopy((grid, placed))
        with patch.object(self.service, "_REPAIR_NODE_LIMIT", 1):
            with patch.object(
                self.service, "_repair_groups", return_value=[("NINJA", "CAR")]
            ):
                with patch.object(
                    self.service, "_ranked_placements",
                    wraps=self.service._ranked_placements,
                ) as rank:
                    result = self.service._repair_layout(grid, placed)
        rank.assert_called()
        self.assertEqual(result, snapshot)
        self.assertEqual((grid, placed), snapshot)
        self.assert_valid_layout(*result)

    def test_connected_backbone_with_unowned_adjacent_run_is_rejected(self):
        grid, placed = self.layout_from_entries(
            (
                ("AT", 0, 0, "h"),
                ("NO", 1, 0, "h"),
                ("AN", 0, 0, "v"),
                ("TO", 0, 1, "v"),
            ),
            size=2,
        )
        self.assert_valid_layout(grid, placed)
        self.assertTrue(self.service._valid_backbone(grid, placed))
        backbone, remaining = self.service._without_words(grid, placed, {"AT"})
        self.assert_connected_cells(backbone)
        self.assertEqual(
            self.service._word_neighbors(backbone, remaining),
            {"NO": {"AN", "TO"}, "AN": {"NO"}, "TO": {"NO"}},
        )
        # AT's letters remain as parts of the down words, but their horizontal
        # adjacency has no across answer after removing AT.
        self.assertFalse(self.service._valid_backbone(backbone, remaining))

    def test_articulation_removal_is_rejected_before_placement_search(self):
        grid, placed = self.repair_fixture()
        neighbors = self.service._word_neighbors(grid, placed)
        self.assertEqual(neighbors["NINJA"], {"CHICKEN", "CAR"})
        self.assertEqual(neighbors["CHICKEN"], {"NINJA"})
        backbone, remaining = self.service._without_words(grid, placed, {"NINJA"})
        self.assertFalse(self.service._valid_backbone(backbone, remaining))
        rank = self.service._ranked_placements

        def rank_connected(current_grid, word):
            self.assert_connected_cells(current_grid)
            return rank(current_grid, word)

        with patch.object(
            self.service, "_ranked_placements", side_effect=rank_connected
        ):
            repaired = self.service._repair_layout(grid, placed)
        self.assert_valid_layout(*repaired)

    def test_speculative_insertions_are_bounded_across_all_repair_passes(self):
        grid, placed = self.repair_fixture()
        state = {"rebuilding": False, "insertions": 0}
        place_letters = self.service._place_letters
        without_words = self.service._without_words

        def count_insertions(*args, **kwargs):
            if not state["rebuilding"]:
                state["insertions"] += 1
            return place_letters(*args, **kwargs)

        def rebuild(*args, **kwargs):
            state["rebuilding"] = True
            try:
                return without_words(*args, **kwargs)
            finally:
                state["rebuilding"] = False

        with patch.object(self.service, "_REPAIR_NODE_LIMIT", 2):
            with patch.object(
                self.service, "_place_letters", side_effect=count_insertions
            ):
                with patch.object(self.service, "_without_words", side_effect=rebuild):
                    repaired = self.service._repair_layout(grid, placed)
        self.assertGreater(state["insertions"], 0)
        self.assertLessEqual(state["insertions"], 2)
        self.assertGreaterEqual(set(repaired[1]), set(placed))
        self.assert_valid_layout(*repaired)

    def test_sample_repairs_preserve_words_density_and_valid_crossings(self):
        for filename in ("small_sample.json", "large_sample.json"):
            with self.subTest(filename=filename):
                clues = json.loads(Path(__file__).with_name(filename).read_text())
                with patch.object(
                    self.service, "_repair_layout", side_effect=lambda g, p: (g, p)
                ):
                    grid, placed = self.service._build_grid(clues)
                original_density = self.service._layout_score(grid, placed)[1]
                repaired_grid, repaired = self.service._repair_layout(grid, placed)
                self.assertGreaterEqual(set(repaired), set(placed))
                self.assertGreaterEqual(
                    self.service._layout_score(repaired_grid, repaired)[1],
                    original_density,
                )
                self.assert_valid_layout(repaired_grid, repaired)

    def test_builder_repairs_only_the_best_layout_once(self):
        clues = json.loads(Path(__file__).with_name("small_sample.json").read_text())
        with patch.object(
            self.service, "_repair_layout", wraps=self.service._repair_layout
        ) as repair:
            result = self.service._build_grid(clues)
        repair.assert_called_once()
        self.assert_valid_layout(*result)

    def test_second_choice_placements_can_repair_two_words_more_compactly(self):
        grid, placed = self.layout_from_entries(
            (
                ("BASSOONIST", 14, 9, "h"),
                ("SOPRANO", 10, 10, "v"),
                ("CHOIR", 12, 13, "v"),
                ("ORCHESTRA", 16, 12, "h"),
                ("PRODUCER", 15, 19, "v"),
                ("GUITARIST", 22, 14, "h"),
                ("COMPOSER", 12, 13, "h"),
                ("ALTO", 20, 17, "v"),
            )
        )
        self.assert_valid_layout(grid, placed)
        with patch.object(self.service, "_REPAIR_PASSES", 1):
            with patch.object(
                self.service, "_repair_groups",
                return_value=[("SOPRANO", "BASSOONIST")],
            ):
                with patch.object(self.service, "_REPAIR_BRANCH_WIDTH", 1):
                    greedy = self.service._repair_layout(grid, placed)
                with patch.object(self.service, "_REPAIR_BRANCH_WIDTH", 3):
                    backtracked = self.service._repair_layout(grid, placed)
        self.assertEqual(set(backtracked[1]), set(placed))
        self.assertGreater(
            self.service._layout_score(*backtracked)[1],
            self.service._layout_score(*greedy)[1],
        )
        self.assert_valid_layout(*greedy)
        self.assert_valid_layout(*backtracked)

    def test_repair_tries_other_word_first_when_first_word_has_no_placement(self):
        grid, placed = self.layout_from_entries(
            (
                ("SAXOPHONIST", 14, 8, "h"),
                ("BUSKER", 12, 8, "v"),
                ("HARPIST", 11, 12, "v"),
                ("BASSIST", 11, 17, "v"),
                ("TENOR", 12, 15, "v"),
                ("TRUMPETER", 16, 1, "h"),
                ("BAND", 11, 17, "h"),
                ("VIOLINIST", 8, 1, "v"),
            )
        )
        self.assert_valid_layout(grid, placed)
        group = ("VIOLINIST", "TRUMPETER")
        backbone, remaining = self.service._without_words(grid, placed, group)
        self.assertTrue(self.service._valid_backbone(backbone, remaining))
        self.assertEqual(self.service._ranked_placements(backbone, group[0]), [])
        self.assertTrue(self.service._ranked_placements(backbone, group[1]))
        with patch.object(self.service, "_REPAIR_PASSES", 1):
            with patch.object(self.service, "_repair_groups", return_value=[group]):
                repaired = self.service._repair_layout(grid, placed)
        self.assertEqual(set(repaired[1]), set(placed))
        self.assertGreater(
            self.service._layout_score(*repaired)[1],
            self.service._layout_score(grid, placed)[1],
        )
        self.assert_valid_layout(*repaired)

    def test_repaired_clues_and_labels_follow_updated_word_positions(self):
        grid, placed = self.repair_fixture()
        grid, placed = self.service._repair_layout(grid, placed)
        clues = {word: f"Clue for {word}" for word in placed}
        starts, across, down = self.service._build_clues(clues, placed)
        grid = self.service._add_numbers_to_grid(grid, starts)
        self.assertEqual(len(across) + len(down), len(placed))
        for entries, direction in ((across, "h"), (down, "v")):
            for entry in entries:
                info = placed[entry["word"]]
                self.assertEqual(info["direction"], direction)
                self.assertEqual(entry["number"], info["number"])
                self.assertEqual(entry["clue"], clues[entry["word"]])
                row, col = info["first_letter"]
                self.assertIn(
                    str(info["number"]), grid[row][col]["label"].split("/")
                )
        self.assert_valid_layout(grid, placed)
