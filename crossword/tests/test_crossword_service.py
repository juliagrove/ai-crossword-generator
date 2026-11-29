import json
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from crossword.services.crossword_service import CrosswordService


class CrosswordPlacementTests(SimpleTestCase):
    def setUp(self):
        self.service = CrosswordService(None)

    def make_grid(self, size=12):
        return [
            [
                {"letter": "-", "across_number": None, "down_number": None}
                for _ in range(size)
            ]
            for _ in range(size)
        ]

    def add_word(self, grid, word, row, col, direction, number=1):
        self.service._place_letters(grid, word, row, col, direction, 0, number)

    def crossing_grid(self, second_word="ATE"):
        grid = self.make_grid()
        self.add_word(grid, "ACE", 2, 1, "v", 1)
        self.add_word(grid, second_word, 2, 3, "v", 2)
        return grid

    def orient(self, grid, direction, row=3, col=1):
        if direction == "h":
            return grid, row, col
        transposed = [
            [
                {
                    "letter": cell["letter"],
                    "across_number": cell["down_number"],
                    "down_number": cell["across_number"],
                }
                for cell in column
            ]
            for column in zip(*grid)
        ]
        return transposed, col, row

    def test_word_can_cross_multiple_existing_words(self):
        for direction in ("h", "v"):
            with self.subTest(direction=direction):
                grid, row, col = self.orient(self.crossing_grid(), direction)
                self.assertTrue(
                    self.service._can_place(grid, "CAT", row, col, direction, 0)
                )
                self.service._place_letters(grid, "CAT", row, col, direction, 0, 3)
                for r, c in ((3, 1), (3, 3)):
                    if direction == "v":
                        r, c = c, r
                    self.assertIsNotNone(grid[r][c]["across_number"])
                    self.assertIsNotNone(grid[r][c]["down_number"])

    def test_conflicting_secondary_crossing_is_rejected(self):
        for direction in ("h", "v"):
            with self.subTest(direction=direction):
                grid, row, col = self.orient(self.crossing_grid("ARE"), direction)
                self.assertFalse(
                    self.service._can_place(grid, "CAT", row, col, direction, 0)
                )

    def test_parallel_overlap_at_any_crossing_is_rejected(self):
        for direction in ("h", "v"):
            for crossing_col in (1, 3):
                with self.subTest(direction=direction, crossing_col=crossing_col):
                    grid = self.crossing_grid()
                    grid[3][crossing_col]["across_number"] = 99
                    grid, row, col = self.orient(grid, direction)
                    self.assertFalse(
                        self.service._can_place(grid, "CAT", row, col, direction, 0)
                    )

    def test_unintended_neighbors_and_joined_endpoints_are_rejected(self):
        for direction in ("h", "v"):
            for blocker in ((2, 2), (4, 2), (3, 0), (3, 4)):
                with self.subTest(direction=direction, blocker=blocker):
                    grid = self.crossing_grid()
                    r, c = blocker
                    grid[r][c]["letter"] = "X"
                    grid, row, col = self.orient(grid, direction)
                    self.assertFalse(
                        self.service._can_place(grid, "CAT", row, col, direction, 0)
                    )

    def test_placement_can_start_at_grid_edge(self):
        for direction in ("h", "v"):
            with self.subTest(direction=direction):
                grid = self.make_grid(3)
                self.add_word(grid, "ACE", 0, 0, "v")
                grid, row, col = self.orient(grid, direction, row=1, col=0)
                self.assertTrue(
                    self.service._can_place(grid, "CAT", row, col, direction, 0)
                )

    def test_out_of_bounds_placements_are_rejected(self):
        for direction in ("h", "v"):
            for word, index in (("TAC", 2), ("CATER", 0)):
                with self.subTest(direction=direction, word=word):
                    grid = self.make_grid(3)
                    self.add_word(grid, "ACE", 0, 0, "v")
                    grid, row, col = self.orient(grid, direction, row=1, col=0)
                    self.assertFalse(
                        self.service._can_place(grid, word, row, col, direction, index)
                    )

    def test_empty_anchor_cannot_create_disconnected_word(self):
        self.assertFalse(
            self.service._can_place(self.make_grid(), "CAT", 3, 1, "h", 0)
        )

    def test_search_tries_both_directions(self):
        for seed_direction, expected_direction in (("h", "v"), ("v", "h")):
            with self.subTest(seed_direction=seed_direction):
                grid = self.make_grid()
                self.add_word(grid, "CAT", 5, 4, seed_direction)
                placement = self.service._find_placement(grid, "CAR")
                self.assertIsNotNone(placement)
                self.assertEqual(placement[2], expected_direction)
                self.assertTrue(
                    self.service._can_place(grid, "CAR", *placement)
                )

    def test_scoring_prefers_more_crossings_over_first_valid_placement(self):
        grid = self.crossing_grid()
        self.add_word(grid, "ACE", 0, 6, "h", 3)
        # This single crossing is visited before the two-crossing bridge.
        self.assertTrue(self.service._can_place(grid, "CAT", 0, 7, "v", 0))
        self.assertEqual(self.service._find_placement(grid, "CAT"), (3, 1, "h", 0))

    def test_scoring_prefers_placement_within_existing_bounds(self):
        grid = self.make_grid()
        self.add_word(grid, "CAT", 5, 4, "h")
        self.add_word(grid, "DOG", 4, 9, "v", 2)
        self.assertTrue(self.service._can_place(grid, "CAR", 5, 4, "v", 0))
        original_bounds = self.service._grid_bounds(grid)
        placement = self.service._find_placement(grid, "CAR")
        self.assertEqual(placement, (5, 5, "v", 1))
        self.service._place_letters(grid, "CAR", *placement, 3)
        self.assertEqual(self.service._grid_bounds(grid), original_bounds)

    def test_scoring_prefers_shorter_uncrossed_arms_when_expansion_is_equal(self):
        grid = self.make_grid()
        self.add_word(grid, "CAT", 5, 4, "h")
        # Crossing at A leaves one letter on each side, instead of a two-letter arm.
        self.assertEqual(self.service._find_placement(grid, "CAR"), (5, 5, "v", 1))

    def test_search_tries_later_matching_cell_in_same_row(self):
        grid = self.make_grid()
        self.add_word(grid, "CHICKEN", 4, 1, "h")
        self.add_word(grid, "HAT", 6, 0, "h", 2)
        self.assertFalse(self.service._can_place(grid, "CAT", 4, 1, "v", 0))
        self.assertEqual(self.service._find_placement(grid, "CAT"), (4, 4, "v", 0))

    def test_search_tries_later_letter_in_candidate_word(self):
        grid = self.make_grid()
        self.add_word(grid, "CAT", 5, 4, "h")
        self.assertIsNone(self.service._find_placement(grid, "DOGS"))
        self.assertEqual(self.service._find_placement(grid, "OAT"), (5, 5, "v", 1))

    def test_skipped_words_are_retried_after_new_word_is_placed(self):
        grid = self.make_grid()
        self.add_word(grid, "CAT", 6, 4, "h")
        self.assertIsNone(self.service._find_placement(grid, "DOG"))
        _, placed = self.service._create_crossword(["DOG", "TOG"], grid)
        self.assertEqual(list(placed), ["TOG", "DOG"])
        self.assertEqual(placed["TOG"]["number"], 2)
        self.assertEqual(placed["DOG"]["number"], 3)

    def test_search_stops_when_no_remaining_words_can_be_placed(self):
        grid = self.make_grid()
        self.add_word(grid, "CAT", 6, 4, "h")
        with patch.object(
            self.service, "_find_placement", wraps=self.service._find_placement
        ) as find:
            _, placed = self.service._create_crossword(["DOG", "EMU"], grid)
        self.assertEqual(placed, {})
        self.assertEqual(find.call_count, 2)

    def test_long_seed_word_fits_inside_grid(self):
        word = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        grid, placed = self.service._build_grid({word: "Alphabet"})
        row, col = placed[word]["first_letter"]
        self.assertEqual(
            "".join(cell["letter"] for cell in grid[row][col:col + len(word)]), word
        )

    def test_layout_selection_keeps_highest_scoring_attempt(self):
        clues = json.loads(Path(__file__).with_name("small_sample.json").read_text())
        attempts = []
        build_attempt = self.service._build_grid_attempt

        def record_attempt(words, grid_size):
            layout = build_attempt(words, grid_size)
            attempts.append((tuple(words), layout))
            return layout

        with (
            patch.object(
                self.service, "_build_grid_attempt", side_effect=record_attempt
            ),
            patch.object(
                self.service,
                "_repair_layout",
                side_effect=lambda grid, placed: (grid, placed),
            ) as repair,
        ):
            result = self.service._build_grid(clues)
        repair.assert_called_once_with(*result)
        self.assertGreater(len({words[0] for words, _ in attempts}), 1)
        self.assertGreater(len({words for words, _ in attempts}), 1)
        self.assertLessEqual(len(attempts), self.service._LAYOUT_ATTEMPTS)
        self.assertEqual(
            self.service._layout_score(*result),
            max(self.service._layout_score(*layout) for _, layout in attempts),
        )
        # Layouts keep their own mutable cells and placement dictionaries.
        for i, (_, layout) in enumerate(attempts):
            for _, other in attempts[i + 1:]:
                self.assertIsNot(layout[0][0][0], other[0][0][0])
                self.assertIsNot(layout[1], other[1])

    def test_layout_score_prioritizes_word_count_then_density_then_crossings(self):
        compact = self.make_grid()
        self.add_word(compact, "CAT", 5, 4, "h")
        spread = self.make_grid()
        self.add_word(spread, "CAT", 5, 4, "h")
        self.add_word(spread, "DOG", 0, 0, "h", 2)
        self.assertGreater(
            self.service._layout_score(spread, {"CAT": {}, "DOG": {}}),
            self.service._layout_score(compact, {"CAT": {}}),
        )
        self.assertGreater(
            self.service._layout_score(compact, {"CAT": {}}),
            self.service._layout_score(spread, {"CAT": {}}),
        )
        crossed = self.make_grid()
        self.add_word(crossed, "CAT", 5, 4, "h")
        crossed[5][5]["down_number"] = 2
        self.assertGreater(
            self.service._layout_score(crossed, {"CAT": {}}),
            self.service._layout_score(compact, {"CAT": {}}),
        )

    def test_layout_search_is_reproducible_and_preserves_global_random_state(self):
        clues = json.loads(Path(__file__).with_name("small_sample.json").read_text())
        random_state = random.getstate()
        first = self.service._build_grid(clues)
        second = self.service._build_grid(clues)
        self.assertEqual(first, second)
        self.assertEqual(random.getstate(), random_state)

    def test_generated_sample_has_consistent_words_clues_and_crossings(self):
        clues = json.loads(Path(__file__).with_name("small_sample.json").read_text())
        generator = SimpleNamespace(generate=Mock(return_value=clues))
        service = CrosswordService(generator)
        with patch.dict("os.environ", {"USE_SAMPLE_CROSSWORD_DATA": "false"}):
            grid, across, down = service.generate("Dogs", "small")
        generator.generate.assert_called_once_with("Dogs", 20, mode="fast")
        entries = across + down
        self.assertGreater(len(entries), 1)
        self.assertEqual(len({entry["number"] for entry in entries}), len(entries))
        for entries_in_direction, direction in ((across, "h"), (down, "v")):
            key = "across_number" if direction == "h" else "down_number"
            for entry in entries_in_direction:
                cells = [
                    (r, c, cell)
                    for r, row in enumerate(grid)
                    for c, cell in enumerate(row)
                    if cell[key] == entry["number"]
                ]
                self.assertEqual(
                    "".join(cell["letter"] for _, _, cell in cells), entry["word"]
                )
                self.assertEqual(entry["clue"], clues[entry["word"]])
                r, c, cell = cells[0]
                self.assertIn(str(entry["number"]), cell["label"].split("/"))
        for row in grid:
            for cell in row:
                if cell["letter"] != "-":
                    self.assertTrue(
                        cell["across_number"] is not None
                        or cell["down_number"] is not None
                    )
